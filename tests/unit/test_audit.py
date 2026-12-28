from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from freezegun import freeze_time

from tsumugi.core.audit import GENESIS_HASH, AuditLog, mask_secrets
from tsumugi.core.store import Store

KEY = b"k" * 32


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path / "tsumugi.db") as s:
        yield s


@pytest.fixture
def audit(store: Store) -> AuditLog:
    return AuditLog(store, instance="test", hmac_key=KEY, retain_days=30)


async def fill(audit: AuditLog, n: int) -> list[int]:
    return [
        await audit.record("tool_call", principal="discord:0000000000000000003", task_id=f"t{i}")
        for i in range(n)
    ]


def raw(store: Store) -> sqlite3.Connection:
    """アプリケーションを経由しない、DB への直接の書き換え(改ざんの模擬)。"""
    return sqlite3.connect(store.path)


async def test_empty_chain_is_valid(audit: AuditLog) -> None:
    report = await audit.verify_report()
    assert report.ok
    assert report.checked == 0
    assert report.head_hash == GENESIS_HASH
    assert await audit.verify() is True


async def test_chain_links_rows(audit: AuditLog, store: Store) -> None:
    await fill(audit, 3)
    rows = await store.fetchall("SELECT prev_hash, hash FROM audit_events ORDER BY id")
    assert rows[0]["prev_hash"] == GENESIS_HASH
    assert rows[1]["prev_hash"] == rows[0]["hash"]
    assert rows[2]["prev_hash"] == rows[1]["hash"]
    assert await audit.head_hash() == rows[2]["hash"]
    report = await audit.verify_report()
    assert report.ok
    assert report.checked == 3
    assert report.head_hash == rows[2]["hash"]


async def test_fields_are_stored(audit: AuditLog, store: Store) -> None:
    await audit.record(
        "approval_granted",
        principal="discord:0000000000000000004",
        name="bob",
        platform="discord",
        channel_id="0000000000000000002",
        task_id="t1",
        tool="filesystem.edit_file",
        level=3,
        approver="discord:0000000000000000003",
        status="ok",
        duration_ms=12,
        plain={"path": "notes/a.txt"},
    )
    row = await store.fetchone("SELECT * FROM audit_events")
    assert row is not None
    assert (row["event"], row["tool_name"], row["level"], row["status"]) == (
        "approval_granted",
        "filesystem.edit_file",
        3,
        "ok",
    )
    detail = json.loads(row["detail_json"])
    assert detail["instance"] == "test"
    assert detail["name"] == "bob"
    assert detail["duration_ms"] == 12
    assert detail["plain"] == {"path": "notes/a.txt"}


async def test_hashed_values_are_hmac_and_body_is_not_stored(audit: AuditLog, store: Store) -> None:
    body = "研究室の秘密の指示: 来週のスケジュールを教えて"
    code = b"import os; os.system('ls')"
    await audit.record("task_submitted", hashed={"prompt": body, "code": code})
    row = await store.fetchone("SELECT * FROM audit_events")
    assert row is not None
    dump = json.dumps(dict(row), ensure_ascii=False)
    assert body not in dump
    assert "os.system" not in dump
    detail = json.loads(row["detail_json"])
    assert detail["hashed"]["prompt"] == hmac.new(KEY, body.encode(), hashlib.sha256).hexdigest()
    assert detail["hashed"]["code"] == hmac.new(KEY, code, hashlib.sha256).hexdigest()
    # 鍵が違えば、同じ入力でもハッシュは一致しない(短い入力の総当たり対策)
    plain_sha = hashlib.sha256(body.encode()).hexdigest()
    assert detail["hashed"]["prompt"] != plain_sha


async def test_hmac_depends_on_key(store: Store) -> None:
    a = AuditLog(store, instance="x", hmac_key=b"a" * 16)
    b = AuditLog(store, instance="x", hmac_key=b"b" * 16)
    assert a.hmac_hex("hello") != b.hmac_hex("hello")
    assert a.hmac_hex("hello") == a.hmac_hex(b"hello")


async def test_weak_key_rejected(store: Store) -> None:
    with pytest.raises(ValueError, match="バイト以上"):
        AuditLog(store, instance="x", hmac_key=b"short")


async def test_invalid_event_and_level_rejected(audit: AuditLog) -> None:
    with pytest.raises(ValueError, match="未知"):
        await audit.record("made_up_event")
    with pytest.raises(ValueError, match="レベル"):
        await audit.record("tool_call", level=9)


async def test_plain_values_are_masked(audit: AuditLog, store: Store) -> None:
    # gitleaks に引っかからないよう、秘密らしい値は実行時に組み立てる
    token = "M" + "A" * 23 + "." + "b" * 6 + "." + "c" * 27
    bearer = "abcdefgh" + "12345678"
    query_secret = "SECRET" + "VALUE"
    short = "abc" + "123"
    await audit.record(
        "tool_call",
        plain={
            "url": "https://user:pw@example.com/a?api_key=" + query_secret + "&x=1",
            "cmd": "curl -H 'Authorization: " + "Bearer " + bearer + "' " + token,
            "nested": {"list": ["token=" + short, "plain text"]},
        },
    )
    row = await store.fetchone("SELECT detail_json FROM audit_events")
    assert row is not None
    text = row["detail_json"]
    for leaked in ("user:pw", query_secret, bearer, token, short):
        assert leaked not in text
    assert "plain text" in text
    assert "example.com/a?api_key=[MASKED]&x=1" in text


def test_mask_secrets_keeps_innocent_text() -> None:
    assert mask_secrets("ls -la /data/workspace") == "ls -la /data/workspace"
    assert mask_secrets("https://example.com/a/b?q=1") == "https://example.com/a/b?q=1"
    assert "BEGIN" not in mask_secrets(
        "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----"
    )


async def test_update_is_rejected_by_trigger(audit: AuditLog, store: Store) -> None:
    await fill(audit, 1)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        async with store.transaction() as conn:
            await conn.execute("UPDATE audit_events SET status = 'x'")


async def test_tamper_with_content_is_detected(audit: AuditLog, store: Store) -> None:
    ids = await fill(audit, 4)
    con = raw(store)
    con.execute("DROP TRIGGER audit_events_no_update")  # 攻撃者が DB を直接触った場合
    con.execute("UPDATE audit_events SET principal = 'discord:evil' WHERE id = ?", (ids[1],))
    con.commit()
    con.close()
    report = await audit.verify_report()
    assert not report.ok
    assert report.bad_id == ids[1]
    assert await audit.verify() is False


async def test_deleting_a_middle_row_is_detected(audit: AuditLog, store: Store) -> None:
    ids = await fill(audit, 4)
    con = raw(store)
    con.execute("DELETE FROM audit_events WHERE id = ?", (ids[1],))
    con.commit()
    con.close()
    report = await audit.verify_report()
    assert not report.ok
    assert report.bad_id == ids[2]


async def test_deleting_the_first_row_is_detected(audit: AuditLog, store: Store) -> None:
    ids = await fill(audit, 3)
    con = raw(store)
    con.execute("DELETE FROM audit_events WHERE id = ?", (ids[0],))
    con.commit()
    con.close()
    report = await audit.verify_report()
    assert not report.ok
    assert report.bad_id == ids[1]


async def test_rewriting_a_row_with_recomputed_hash_breaks_next_row(
    audit: AuditLog, store: Store
) -> None:
    ids = await fill(audit, 3)
    con = raw(store)
    con.execute("DROP TRIGGER audit_events_no_update")
    con.execute("UPDATE audit_events SET hash = ? WHERE id = ?", ("f" * 64, ids[0]))
    con.commit()
    con.close()
    report = await audit.verify_report()
    assert not report.ok
    assert report.bad_id == ids[0]


async def test_purge_keeps_chain_verifiable_with_checkpoint(store: Store) -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    now = {"t": t0}
    audit = AuditLog(store, instance="x", hmac_key=KEY, retain_days=30, clock=lambda: now["t"])
    await audit.record("tool_call", task_id="old1")
    now["t"] = t0 + timedelta(days=1)
    await audit.record("tool_call", task_id="old2")
    now["t"] = t0 + timedelta(days=40)
    await audit.record("tool_call", task_id="new1")
    now["t"] = t0 + timedelta(days=41)
    await audit.record("tool_call", task_id="new2")

    assert await audit.purge_expired() == 2
    remaining = await store.fetchall("SELECT task_id FROM audit_events ORDER BY id")
    assert [r["task_id"] for r in remaining] == ["new1", "new2"]
    cps = await store.fetchall("SELECT * FROM audit_checkpoints")
    assert len(cps) == 1
    assert (await audit.verify_report()).ok
    assert (await audit.verify_report()).checked == 2
    # 整理のあとに追記しても、チェーンは続く
    await audit.record("tool_call", task_id="new3")
    assert (await audit.verify_report()).checked == 3
    # 期限内だけなら、何も削除しない
    assert await audit.purge_expired() == 0


async def test_verify_reads_one_snapshot_while_another_process_purges(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """チェックポイントと行の読み取りの間に整理が走っても、改ざんと誤判定しない。"""
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    now = {"t": t0}
    audit = AuditLog(store, instance="x", hmac_key=KEY, retain_days=30, clock=lambda: now["t"])
    await audit.record("tool_call")
    now["t"] = t0 + timedelta(days=40)
    await audit.record("tool_call")

    async with await Store.open_readonly(store.path) as reader:
        verifier = AuditLog(reader, instance="x", hmac_key=KEY)
        fetchone = reader.fetchone

        async def purge_after_checkpoint(sql: str, *args: Any) -> Any:
            row = await fetchone(sql, *args)
            assert await audit.purge_expired() == 1
            return row

        monkeypatch.setattr(reader, "fetchone", purge_after_checkpoint)
        report = await verifier.verify_report()
    assert report.ok, report.error
    assert report.checked == 2


async def test_readonly_store_ignores_uncommitted_rows_and_cannot_write(
    audit: AuditLog, store: Store
) -> None:
    await fill(audit, 2)
    async with store.transaction() as conn:
        await conn.execute(
            "INSERT INTO audit_events (ts, event, detail_json, prev_hash, hash)"
            " VALUES ('', 'tool_call', '{}', 'x', 'y')"
        )
        async with await Store.open_readonly(store.path) as reader:
            report = await AuditLog(reader, instance="test", hmac_key=KEY).verify_report()
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                async with reader.read_transaction() as ro:
                    await ro.execute("DELETE FROM audit_events")
        await conn.execute("DELETE FROM audit_events WHERE hash = 'y'")
    assert report.ok
    assert report.checked == 2


async def test_purge_all_expired_then_append(store: Store) -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    now = {"t": t0}
    audit = AuditLog(store, instance="x", hmac_key=KEY, retain_days=30, clock=lambda: now["t"])
    await audit.record("tool_call")
    await audit.record("tool_call")
    head = await audit.head_hash()
    now["t"] = t0 + timedelta(days=100)
    assert await audit.purge_expired() == 2
    assert await audit.head_hash() == head  # チェックポイントが先頭を引き継ぐ
    assert (await audit.verify_report()).ok
    await audit.record("tool_call")
    report = await audit.verify_report()
    assert report.ok
    assert report.checked == 1


async def test_checkpoint_tampering_is_detected(store: Store) -> None:
    t0 = datetime(2026, 1, 1, tzinfo=UTC)
    now = {"t": t0}
    audit = AuditLog(store, instance="x", hmac_key=KEY, retain_days=30, clock=lambda: now["t"])
    await audit.record("tool_call")
    now["t"] = t0 + timedelta(days=40)
    await audit.record("tool_call")
    await audit.purge_expired()
    con = raw(store)
    con.execute("UPDATE audit_checkpoints SET last_hash = ?", ("0" * 63 + "1",))
    con.commit()
    con.close()
    assert not (await audit.verify_report()).ok


@freeze_time("2026-03-04 05:06:07")
async def test_timestamp_uses_utc_clock(audit: AuditLog, store: Store) -> None:
    await audit.record("tool_call")
    row = await store.fetchone("SELECT ts FROM audit_events")
    assert row is not None
    assert row["ts"].startswith("2026-03-04T05:06:07")
    assert row["ts"].endswith("+00:00")


async def test_concurrent_records_keep_chain_valid(audit: AuditLog) -> None:
    import asyncio

    await asyncio.gather(*(audit.record("tool_call", task_id=str(i)) for i in range(20)))
    report = await audit.verify_report()
    assert report.ok
    assert report.checked == 20
