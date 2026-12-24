"""自前の簡単なマイグレーション(docs/DESIGN.md 5.1 節)。

- `migrations/0001_init.sql` のように、番号付きの SQL ファイルを置く(番号は 1 から連続)。
- `schema_meta.version` と比較して、未適用のものを順に、**1 つのトランザクション**で適用する。
- ダウングレードは行わない(DB の版がコードより新しい場合はエラー)。
- 適用前に、既存の DB はオンラインバックアップ API でバックアップする。
"""

from __future__ import annotations

import contextlib
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path

import aiosqlite

_FILE_RE = re.compile(r"^(\d{4})_([A-Za-z0-9_]+)\.sql$")


class MigrationError(Exception):
    """マイグレーションの定義が不正、または適用に失敗した。"""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def load_migrations(directory: Path | None = None) -> list[Migration]:
    """SQL ファイルを読み、番号順に返す。番号が 1 から連続していなければ MigrationError。"""
    items: list[Migration] = []
    if directory is None:
        source = resources.files("tsumugi.core.store").joinpath("migrations")
        entries = [(e.name, e.read_text(encoding="utf-8")) for e in source.iterdir() if e.is_file()]
    else:
        entries = [(p.name, p.read_text(encoding="utf-8")) for p in directory.iterdir()]
    for name, text in entries:
        m = _FILE_RE.match(name)
        if m is None:
            if name.endswith(".sql"):
                raise MigrationError(f"マイグレーションのファイル名が不正です: {name}")
            continue
        items.append(Migration(int(m.group(1)), m.group(2), text))
    items.sort(key=lambda x: x.version)
    for expected, mig in enumerate(items, start=1):
        if mig.version != expected:
            raise MigrationError(
                "マイグレーションの番号が連続していません"
                f"(期待 {expected:04d}、実際 {mig.version:04d})"
            )
    return items


async def current_version(conn: aiosqlite.Connection) -> int:
    """DB の現在の版。schema_meta がなければ 0。"""
    async with conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_meta'"
    ) as cur:
        if await cur.fetchone() is None:
            return 0
    async with conn.execute("SELECT version FROM schema_meta") as cur:
        row = await cur.fetchone()
    return int(row[0]) if row is not None else 0


async def _backup(conn: aiosqlite.Connection, db_path: Path, version: int) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    target_path = db_path.with_name(f"{db_path.name}.pre-migrate-v{version}-{stamp}.bak")
    target = sqlite3.connect(target_path)
    try:
        await conn.backup(target)
    finally:
        target.close()
    target_path.chmod(0o600)
    return target_path


async def migrate(
    conn: aiosqlite.Connection,
    db_path: Path,
    migrations: Sequence[Migration] | None = None,
    *,
    backup: bool = True,
) -> list[int]:
    """未適用のマイグレーションを順に適用し、適用した版の一覧を返す。

    `conn` は `isolation_level=None`(自動コミット。トランザクションは自前で管理)で開くこと。
    """
    migs = list(load_migrations() if migrations is None else migrations)
    latest = migs[-1].version if migs else 0
    version = await current_version(conn)
    if version > latest:
        raise MigrationError(
            f"DB の版({version})がコードの版({latest})より新しいです。ダウングレードはできません"
        )
    pending = [m for m in migs if m.version > version]
    if not pending:
        return []
    if backup and version > 0:
        await _backup(conn, db_path, version)

    script = ["BEGIN IMMEDIATE;"]
    for m in pending:
        script.append(f"-- migration {m.version:04d}_{m.name}")
        script.append(m.sql.rstrip() + "\n")
        script.append(f"UPDATE schema_meta SET version = {m.version};")
    script.append("COMMIT;")
    try:
        await conn.executescript("\n".join(script))
    except sqlite3.Error as e:
        with contextlib.suppress(sqlite3.Error):  # すでにロールバック済みの場合がある
            await conn.execute("ROLLBACK")
        raise MigrationError(f"マイグレーションの適用に失敗しました: {e}") from e
    return [m.version for m in pending]
