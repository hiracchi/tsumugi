from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from tsumugi.core.store import MigrationError, Store
from tsumugi.core.store.migrate import Migration, current_version, load_migrations


def mig(version: int, sql: str, name: str = "m") -> Migration:
    return Migration(version, name, sql)


V1 = mig(
    1, "CREATE TABLE schema_meta (version INTEGER NOT NULL);\nINSERT INTO schema_meta VALUES (0);"
)
V2 = mig(2, "CREATE TABLE t (id INTEGER PRIMARY KEY, v TEXT);")


async def test_open_sets_pragmas_and_applies_real_migrations(tmp_path: Path) -> None:
    async with await Store.open(tmp_path / "sub" / "tsumugi.db") as store:
        row = await store.fetchone("PRAGMA journal_mode")
        assert row is not None
        assert row[0] == "wal"
        row = await store.fetchone("PRAGMA foreign_keys")
        assert row is not None
        assert row[0] == 1
        latest = load_migrations()[-1].version
        assert store.applied_migrations == list(range(1, latest + 1))
        tables = {
            r["name"]
            for r in await store.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"schema_meta", "audit_events", "audit_checkpoints"} <= tables


async def test_reopen_is_noop(tmp_path: Path) -> None:
    path = tmp_path / "a.db"
    async with await Store.open(path):
        pass
    async with await Store.open(path) as store:
        assert store.applied_migrations == []
    assert not list(tmp_path.glob("*.bak"))  # 適用がなければバックアップも取らない


async def test_incremental_upgrade_with_backup(tmp_path: Path) -> None:
    path = tmp_path / "a.db"
    async with await Store.open(path, migrations=[V1]) as store:
        assert store.applied_migrations == [1]
    async with await Store.open(path, migrations=[V1, V2]) as store:
        assert store.applied_migrations == [2]
        row = await store.fetchone("SELECT version FROM schema_meta")
        assert row is not None
        assert row[0] == 2
    backups = list(tmp_path.glob("a.db.pre-migrate-v1-*.bak"))
    assert len(backups) == 1
    # バックアップは適用前の版(v1)
    con = sqlite3.connect(backups[0])
    try:
        assert con.execute("SELECT version FROM schema_meta").fetchone() == (1,)
        assert con.execute("SELECT name FROM sqlite_master WHERE name = 't'").fetchone() is None
    finally:
        con.close()


async def test_fresh_db_makes_no_backup(tmp_path: Path) -> None:
    async with await Store.open(tmp_path / "a.db", migrations=[V1, V2]):
        pass
    assert not list(tmp_path.glob("*.bak"))


async def test_failure_rolls_back_all_pending(tmp_path: Path) -> None:
    path = tmp_path / "a.db"
    async with await Store.open(path, migrations=[V1]):
        pass
    bad = mig(3, "CREATE TABLE ok (id INTEGER); THIS IS NOT SQL;")
    with pytest.raises(MigrationError):
        await Store.open(path, migrations=[V1, V2, bad])
    async with await Store.open(path, migrations=[V1], backup=False) as store:
        assert await current_version(store._conn) == 1
        names = {r["name"] for r in await store.fetchall("SELECT name FROM sqlite_master")}
        assert "t" not in names  # V2 も、同じトランザクションなので巻き戻る
        assert "ok" not in names


async def test_downgrade_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "a.db"
    async with await Store.open(path, migrations=[V1, V2]):
        pass
    with pytest.raises(MigrationError, match="新しい"):
        await Store.open(path, migrations=[V1])


def test_load_migrations_validates_names_and_numbers(tmp_path: Path) -> None:
    (tmp_path / "0001_a.sql").write_text("SELECT 1;")
    (tmp_path / "0003_c.sql").write_text("SELECT 1;")
    (tmp_path / "notes.txt").write_text("ignored")
    with pytest.raises(MigrationError, match="連続"):
        load_migrations(tmp_path)
    (tmp_path / "0002_b.sql").write_text("SELECT 1;")
    assert [m.version for m in load_migrations(tmp_path)] == [1, 2, 3]
    (tmp_path / "bad.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="ファイル名"):
        load_migrations(tmp_path)


def test_packaged_migrations_are_contiguous() -> None:
    migs = load_migrations()
    assert migs
    assert [m.version for m in migs] == list(range(1, len(migs) + 1))


async def test_transaction_commit_and_rollback(tmp_path: Path) -> None:
    async with await Store.open(tmp_path / "a.db", migrations=[V1, V2]) as store:
        async with store.transaction() as conn:
            await conn.execute("INSERT INTO t (v) VALUES ('kept')")

        async def failing() -> None:
            async with store.transaction() as conn:
                await conn.execute("INSERT INTO t (v) VALUES ('lost')")
                raise RuntimeError("boom")

        with pytest.raises(RuntimeError):
            await failing()
        rows = await store.fetchall("SELECT v FROM t")
        assert [r["v"] for r in rows] == ["kept"]


async def test_foreign_keys_enforced(tmp_path: Path) -> None:
    fk = mig(
        2,
        "CREATE TABLE p (id INTEGER PRIMARY KEY);"
        "CREATE TABLE c (id INTEGER PRIMARY KEY, p INTEGER REFERENCES p(id));",
    )
    async with await Store.open(tmp_path / "a.db", migrations=[V1, fk]) as store:
        with pytest.raises(sqlite3.IntegrityError):
            async with store.transaction() as conn:
                await conn.execute("INSERT INTO c (p) VALUES (999)")
