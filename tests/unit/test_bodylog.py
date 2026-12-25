from __future__ import annotations

import asyncio
import stat
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tsumugi.core.audit import AuditLog
from tsumugi.core.bodylog import BodyLog, run_purge_loop
from tsumugi.core.store import Store

ADMIN = "discord:0000000000000000003"
MEMBER = "discord:0000000000000000004"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 1, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
async def store(tmp_path: Path) -> AsyncIterator[Store]:
    async with await Store.open(tmp_path / "tsumugi.db") as s:
        yield s


@pytest.fixture
def audit(store: Store) -> AuditLog:
    return AuditLog(store, instance="t", hmac_key=b"k" * 32)


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
async def bodylog(tmp_path: Path, audit: AuditLog, clock: Clock) -> AsyncIterator[BodyLog]:
    log = await BodyLog.open(tmp_path, audit=audit, is_admin={ADMIN}.__contains__, clock=clock)
    yield log
    await log.close()


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


async def test_separate_file_with_narrow_permissions(tmp_path: Path, bodylog: BodyLog) -> None:
    await bodylog.write("t1", "prompt", "指示の全文\ud800", principal=MEMBER)
    await bodylog.write_attachment("t1", "../../x.txt", b"data", principal=MEMBER)
    assert mode(tmp_path / "bodylog.db") == 0o600
    assert mode(tmp_path / "bodylog_blobs") == 0o700
    records = await bodylog.read("t1", viewer=ADMIN)
    blob = records[1].blob_path
    assert blob is not None
    assert blob.parent == tmp_path / "bodylog_blobs"
    assert blob.read_bytes() == b"data"
    assert mode(blob) == 0o600
    assert records[0].content == "指示の全文?"


async def test_only_admin_reads_and_views_are_audited(bodylog: BodyLog, store: Store) -> None:
    await bodylog.write("t1", "reply", "回答", principal=MEMBER)
    with pytest.raises(PermissionError):
        await bodylog.read("t1", viewer=MEMBER)  # 本人でも読めない
    assert len(await bodylog.read("t1", viewer=ADMIN)) == 1
    rows = await store.fetchall("SELECT event, principal, task_id FROM audit_events ORDER BY id")
    assert [tuple(r) for r in rows] == [
        ("access_denied", MEMBER, "t1"),
        ("bodylog_viewed", ADMIN, "t1"),
    ]


async def test_no_read_without_audit(bodylog: BodyLog, store: Store) -> None:
    async with store.transaction() as conn:
        await conn.execute("DROP TABLE audit_events")
    with pytest.raises(Exception, match="audit_events"):
        await bodylog.read("t1", viewer=ADMIN)


async def test_expiry(tmp_path: Path, bodylog: BodyLog, clock: Clock) -> None:
    await bodylog.write_attachment("old", "a", b"x", principal=MEMBER)
    clock.now += timedelta(days=45)
    await bodylog.write("new", "prompt", "p", principal=MEMBER)
    assert await bodylog.purge_expired() == 0
    clock.now += timedelta(days=45)
    assert await bodylog.read("old", viewer=ADMIN) == []  # 削除前でも返さない
    assert await bodylog.purge_expired() == 1
    assert list((tmp_path / "bodylog_blobs").iterdir()) == []
    assert len(await bodylog.read("new", viewer=ADMIN)) == 1


async def test_unknown_kind_and_failed_attachment(tmp_path: Path, bodylog: BodyLog) -> None:
    with pytest.raises(ValueError, match="未知"):
        await bodylog.write("t", "other", "x", principal=MEMBER)  # type: ignore[arg-type]
    with pytest.raises(Exception, match=r"."):
        await bodylog.write_attachment("t", "a", b"x", principal=None)  # type: ignore[arg-type]
    assert list((tmp_path / "bodylog_blobs").iterdir()) == []


async def test_purge_loop_continues_after_errors() -> None:
    calls: list[str] = []
    second_round = asyncio.Event()

    async def bad() -> int:
        calls.append("bad")
        raise RuntimeError

    async def good() -> int:
        calls.append("good")
        if calls.count("good") >= 2:
            second_round.set()
        return 0

    task = asyncio.create_task(run_purge_loop([bad, good], interval_sec=0.01))
    async with asyncio.timeout(5):
        await second_round.wait()
    task.cancel()
    assert calls[:2] == ["bad", "good"]
