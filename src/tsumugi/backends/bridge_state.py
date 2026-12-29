"""ブリッジの永続状態: 自分が開始したセッションの台帳と、`request_id` の記録。

- 台帳にないセッションは、操作させない(bot を奪われても、ほかの外部セッションに触れない)。
- 要求は、実行の**前に**記録する。実行の途中でブリッジが落ちても、同じ ID の再送は実行しない。
- 本文は保存しない(要求の内容はハッシュだけ)。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# request_id の記録を残す期間。これより古い再送は、防げない
RETAIN_DAYS = 7

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    external_id   TEXT PRIMARY KEY,
    workspace_key TEXT NOT NULL,
    active        INTEGER NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    op         TEXT NOT NULL,
    request_id TEXT NOT NULL,
    digest     TEXT NOT NULL,
    status     TEXT NOT NULL,
    result     TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (op, request_id)
);
"""


@dataclass(frozen=True)
class SessionEntry:
    external_id: str
    workspace_key: str
    active: bool


@dataclass(frozen=True)
class RequestEntry:
    digest: str
    status: str  # pending、done、unknown
    result: dict[str, Any] | None


def digest(params: dict[str, Any]) -> str:
    text = json.dumps(params, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


class BridgeState:
    """小さな SQLite。呼び出しは短いので、同期のまま使う。"""

    def __init__(self, path: Path) -> None:
        self._conn = sqlite3.connect(path, isolation_level=None)
        path.chmod(0o600)
        self._conn.execute("PRAGMA journal_mode = WAL")
        # 実行の前の記録は、電源断でも残す
        self._conn.execute("PRAGMA synchronous = FULL")
        self._conn.executescript(_SCHEMA)
        cutoff = (_now() - timedelta(days=RETAIN_DAYS)).isoformat()
        self._conn.execute("DELETE FROM requests WHERE created_at < ?", (cutoff,))

    def close(self) -> None:
        self._conn.close()

    # ---- セッション ----

    def session(self, external_id: str) -> SessionEntry | None:
        row = self._conn.execute(
            "SELECT external_id, workspace_key, active FROM sessions WHERE external_id = ?",
            (external_id,),
        ).fetchone()
        return None if row is None else SessionEntry(row[0], row[1], bool(row[2]))

    def add_session(self, external_id: str, workspace_key: str) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO sessions (external_id, workspace_key, active, created_at)"
            " VALUES (?, ?, 1, ?)",
            (external_id, workspace_key, _now().isoformat()),
        )

    def set_active(self, external_id: str, active: bool) -> None:
        self._conn.execute(
            "UPDATE sessions SET active = ? WHERE external_id = ?", (int(active), external_id)
        )

    def active_sessions(self) -> list[SessionEntry]:
        rows = self._conn.execute(
            "SELECT external_id, workspace_key, active FROM sessions WHERE active = 1"
        ).fetchall()
        return [SessionEntry(r[0], r[1], True) for r in rows]

    # ---- request_id ----

    def request(self, op: str, request_id: str) -> RequestEntry | None:
        row = self._conn.execute(
            "SELECT digest, status, result FROM requests WHERE op = ? AND request_id = ?",
            (op, request_id),
        ).fetchone()
        if row is None:
            return None
        return RequestEntry(row[0], row[1], None if row[2] is None else json.loads(row[2]))

    def begin(self, op: str, request_id: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO requests (op, request_id, digest, status, created_at)"
            " VALUES (?, ?, ?, 'pending', ?)",
            (op, request_id, value, _now().isoformat()),
        )

    def finish(self, op: str, request_id: str, result: dict[str, Any]) -> None:
        self._conn.execute(
            "UPDATE requests SET status = 'done', result = ? WHERE op = ? AND request_id = ?",
            (json.dumps(result), op, request_id),
        )

    def mark_unknown(self, op: str, request_id: str) -> None:
        self._conn.execute(
            "UPDATE requests SET status = 'unknown' WHERE op = ? AND request_id = ?",
            (op, request_id),
        )

    def forget(self, op: str, request_id: str) -> None:
        """実行していないと分かった要求は、記録を消して、やり直せるようにする。"""
        self._conn.execute("DELETE FROM requests WHERE op = ? AND request_id = ?", (op, request_id))
