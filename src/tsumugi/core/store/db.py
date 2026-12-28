"""aiosqlite の接続とトランザクション(docs/DESIGN.md 5.1 節)。

WAL モード、外部キー有効。アクセスはこの層に集約する。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Self

import aiosqlite

from tsumugi.core.store.migrate import Migration, migrate

logger = logging.getLogger(__name__)


async def uncancellable[T](operation: Awaitable[T]) -> T:
    """何度取り消されても操作の完了まで待ち、そのあとで取り消しを呼び出し元に伝える。

    記録(監査、承認、本文ログ)とトランザクションの区切りが、取り消しで欠けないようにする。
    """
    task = asyncio.ensure_future(operation)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.wait([task])  # wait は、取り消されても task を取り消さない
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled is not None:
        if (error := task.exception()) is not None:  # 取り出さないと、警告が出る
            logger.error("取り消し中の操作が失敗しました: %r", error)
        raise cancelled
    return task.result()


def _readonly_uri(path: Path) -> str:
    return f"{path.resolve().as_uri()}?mode=ro"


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

    @classmethod
    async def open_readonly(cls, path: Path) -> Self:
        """既存の DB を読み取り専用で開く。作成もマイグレーションもしない。

        WAL なので、ほかのプロセス(動作中の bot)が書き込んでいても読める。
        """
        conn = await aiosqlite.connect(_readonly_uri(path), uri=True, isolation_level=None)
        conn.row_factory = aiosqlite.Row
        try:
            await conn.execute("PRAGMA busy_timeout = 5000")
        except BaseException:
            await conn.close()
            raise
        return cls(conn, path)

    async def close(self) -> None:
        await self._conn.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """書き込みトランザクション(BEGIN IMMEDIATE)。例外や取り消しならロールバックする。

        aiosqlite は、await が取り消されても操作を別スレッドで実行する。このため BEGIN、COMMIT、
        ROLLBACK は完了を待ち、接続がトランザクションの外に戻ってからロックを手放す。
        """
        async with self._tx_lock:
            try:
                await uncancellable(self._conn.execute("BEGIN IMMEDIATE"))
                yield self._conn
                await uncancellable(self._conn.execute("COMMIT"))
            finally:
                if self._conn.in_transaction:
                    await uncancellable(self._conn.execute("ROLLBACK"))

    @asynccontextmanager
    async def read_transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """読み取りトランザクション。中の複数の読み取りは、同じ時点の内容(スナップショット)を見る。"""
        async with self._tx_lock:
            try:
                await uncancellable(self._conn.execute("BEGIN"))
                yield self._conn
            finally:
                if self._conn.in_transaction:
                    await uncancellable(self._conn.execute("ROLLBACK"))

    async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[aiosqlite.Row]:
        async with self._conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> aiosqlite.Row | None:
        async with self._conn.execute(sql, params) as cur:
            return await cur.fetchone()
