"""aiosqlite の接続とトランザクション(docs/DESIGN.md 5.1 節)。

WAL モード、外部キー有効。アクセスはこの層に集約する。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Self

import aiosqlite

from tsumugi.core.store.migrate import Migration, migrate


class Store:
    """1 つの SQLite ファイルへの接続。トランザクションは直列化される。"""

    def __init__(self, conn: aiosqlite.Connection, path: Path) -> None:
        self._conn = conn
        self.path = path
        self._tx_lock = asyncio.Lock()
        self.applied_migrations: list[int] = []

    @classmethod
    async def open(
        cls,
        path: Path,
        *,
        migrations: Sequence[Migration] | None = None,
        backup: bool = True,
        run_migrations: bool = True,
    ) -> Self:
        """DB を開き、WAL と外部キーを有効にして、未適用のマイグレーションを適用する。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: 自動コミット。トランザクションは transaction() で明示的に管理する
        conn = await aiosqlite.connect(path, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        try:
            await conn.execute("PRAGMA journal_mode = WAL")
            await conn.execute("PRAGMA foreign_keys = ON")
            await conn.execute("PRAGMA synchronous = NORMAL")
            await conn.execute("PRAGMA busy_timeout = 5000")
            applied = await migrate(conn, path, migrations, backup=backup) if run_migrations else []
        except BaseException:
            await conn.close()
            raise
        store = cls(conn, path)
        store.applied_migrations = applied
        return store

    async def close(self) -> None:
        await self._conn.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """書き込みトランザクション(BEGIN IMMEDIATE)。例外ならロールバックする。"""
        async with self._tx_lock:
            await self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                await self._conn.execute("ROLLBACK")
                raise
            else:
                await self._conn.execute("COMMIT")

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        async with self._conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Row | None:
        async with self._conn.execute(sql, params) as cur:
            return await cur.fetchone()
