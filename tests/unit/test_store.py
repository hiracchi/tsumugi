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


async def test_upgrade_from_v3_to_v4_preserves_existing_data(tmp_path: Path) -> None:
    all_migs = load_migrations()
    v3_migs = [m for m in all_migs if m.version <= 3]
    v4_migs = [m for m in all_migs if m.version <= 4]
    assert [m.version for m in v3_migs] == [1, 2, 3]
    assert [m.version for m in v4_migs] == [1, 2, 3, 4]

    db_path = tmp_path / "upgrade.db"
    async with await Store.open(db_path, migrations=v3_migs) as store, store.transaction() as conn:
        await conn.execute(
            "INSERT INTO audit_events (ts, event, detail_json, prev_hash, hash)"
            " VALUES ('2026-12-28T00:00:00+00:00', 'tool_call', '{}', ?, ?)",
            ("0" * 64, "1" * 64),
        )
        await conn.execute(
            "INSERT INTO approvals (id, task_id, tool_name, level, args_hash, requester,"
            " requested_at) VALUES ('ap-1', 't-1', 'fetch.fetch', 3, 'h', 'discord:1',"
            " '2026-12-28T00:00:00+00:00')"
        )
        await conn.execute(
            "INSERT INTO tasks (id, principal, platform, channel_id, preset, status,"
            " created_at, position) VALUES ('t-1', 'discord:1', 'discord', 'ch-1', 'fast',"
            " 'done', '2026-12-28T00:00:00+00:00', 1)"
        )
        await conn.execute(
            "INSERT INTO conversations (platform, channel_id, principal, isolation_key)"
            " VALUES ('discord', 'ch-1', 'discord:1', 'iso-1')"
        )
        await conn.execute(
            "INSERT INTO messages (conversation_id, role, content, created_at)"
            " VALUES (1, 'user', '既存の会話', '2026-12-28T00:00:00+00:00')"
        )
        await conn.execute(
            "INSERT INTO settings (scope, key, value, updated_by, updated_at)"
            " VALUES ('instance', 'default_preset', 'fast', 'discord:1',"
            " '2026-12-28T00:00:00+00:00')"
        )

    async with await Store.open(db_path, migrations=v4_migs) as store:
        assert store.applied_migrations == [4]
        ver = await store.fetchone("SELECT version FROM schema_meta")
        assert ver is not None
        assert ver[0] == 4

        audit_row = await store.fetchone("SELECT event, hash FROM audit_events")
        assert audit_row is not None
        assert tuple(audit_row) == ("tool_call", "1" * 64)
        ap_row = await store.fetchone("SELECT id, tool_name FROM approvals")
        assert ap_row is not None
        assert tuple(ap_row) == ("ap-1", "fetch.fetch")
        task_row = await store.fetchone("SELECT id, status FROM tasks")
        assert task_row is not None
        assert tuple(task_row) == ("t-1", "done")
        msg_row = await store.fetchone("SELECT content FROM messages")
        assert msg_row is not None
        assert msg_row["content"] == "既存の会話"
        setting_row = await store.fetchone(
            "SELECT value FROM settings WHERE key = 'default_preset'"
        )
        assert setting_row is not None
        assert setting_row["value"] == "fast"

        tables = {
            r["name"]
            for r in await store.fetchall("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"hub_sessions", "hub_events"} <= tables
        assert "hub_devices" not in tables
