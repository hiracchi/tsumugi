"""本文ログ(層 2: 短期、別の SQLite ファイル、期限で自動削除)(docs/DESIGN.md 4.4 節)。

閲覧は admin のみで、閲覧と拒否は監査ログに残す。秘密が入りうるので、ファイルの権限を絞る。
"""

from __future__ import annotations

import asyncio
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Self, get_args

from tsumugi.core.audit import AuditLog
from tsumugi.core.store.db import Store, uncancellable
from tsumugi.core.store.migrate import load_migrations
from tsumugi.core.types import PrincipalId

logger = logging.getLogger(__name__)

DB_NAME = "bodylog.db"
BLOB_DIR = "bodylog_blobs"
_MIGRATIONS_DIR = Path(__file__).parent / "store" / "bodylog_migrations"

Kind = Literal["prompt", "attachment", "reply", "tool_args", "tool_result"]


@dataclass(frozen=True)
class BodyRecord:
    id: int
    task_id: str
    principal: PrincipalId
    kind: str
    content: str | None
    filename: str | None
    blob_path: Path | None
    created_at: str


def _prepare_files(data_dir: Path) -> Path:
    """DB と添付の置き場所を、所有者だけが読める権限で用意し、DB のパスを返す。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / DB_NAME
    # SQLite が作る前に 0600 で作る(-wal と -shm は本体の権限を引き継ぐ)
    os.close(os.open(path, os.O_CREAT | os.O_WRONLY, 0o600))
    path.chmod(0o600)
    blobs = data_dir / BLOB_DIR
    blobs.mkdir(mode=0o700, exist_ok=True)
    blobs.chmod(0o700)
    return path


def _storable(text: str) -> str:
    """対になっていないサロゲートは、SQLite に保存できないので置き換える。"""
    return text.encode("utf-8", "replace").decode("utf-8")


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


class BodyLog:
    def __init__(
        self,
        store: Store,
        data_dir: Path,
        *,
        audit: AuditLog,
        is_admin: Callable[[PrincipalId], bool],
        retain_days: int,
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._blob_dir = data_dir / BLOB_DIR
        self._audit = audit
        self._is_admin = is_admin
        self._retain_days = retain_days
        self._clock = clock

    @classmethod
    async def open(
        cls,
        data_dir: Path,
        *,
        audit: AuditLog,
        is_admin: Callable[[PrincipalId], bool],
        retain_days: int = 90,
        clock: Callable[[], datetime] = _utcnow,
    ) -> Self:
        path = _prepare_files(data_dir)
        store = await Store.open(path, migrations=load_migrations(_MIGRATIONS_DIR))
        await store.fetchall("PRAGMA secure_delete = ON")
        return cls(
            store,
            data_dir,
            audit=audit,
            is_admin=is_admin,
            retain_days=retain_days,
            clock=clock,
        )

    async def close(self) -> None:
        await self._store.close()

    async def _insert(
        self,
        task_id: str,
        principal: PrincipalId,
        kind: Kind,
        *,
        content: str | None = None,
        filename: str | None = None,
        blob_name: str | None = None,
    ) -> None:
        if kind not in get_args(Kind):
            raise ValueError(f"未知の種類です: {kind!r}")
        now = self._clock()
        task_id, principal = _storable(task_id), _storable(principal)
        content = None if content is None else _storable(content)
        filename = None if filename is None else _storable(filename)
        async with self._store.transaction() as conn:
            await conn.execute(
                "INSERT INTO body_records (task_id, principal, kind, content, filename,"
                " blob_path, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    principal,
                    kind,
                    content,
                    filename,
                    blob_name,
                    _iso(now),
                    _iso(now + timedelta(days=self._retain_days)),
                ),
            )

    async def write(
        self, task_id: str, kind: Kind, content: str, *, principal: PrincipalId
    ) -> None:
        await uncancellable(self._insert(task_id, principal, kind, content=content))

    async def write_attachment(
        self, task_id: str, filename: str, data: bytes, *, principal: PrincipalId
    ) -> None:
        """添付の実体はファイルに置き、DB にはパスだけを持つ。名前は利用者の指定を使わない。"""

        async def store() -> None:
            blob_name = uuid.uuid4().hex
            blob = self._blob_dir / blob_name
            fd = os.open(blob, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            try:
                await self._insert(
                    task_id, principal, "attachment", filename=filename, blob_name=blob_name
                )
            except BaseException:
                blob.unlink(missing_ok=True)
                raise

        await uncancellable(store())

    async def read(self, task_id: str, *, viewer: PrincipalId) -> list[BodyRecord]:
        """admin だけが読める。閲覧を監査に記録できなければ、返さない。"""
        allowed = self._is_admin(viewer)
        await self._audit.record(
            "bodylog_viewed" if allowed else "access_denied",
            principal=viewer,
            task_id=task_id,
            status="success" if allowed else "denied",
            plain={"target": "bodylog"},
        )
        if not allowed:
            raise PermissionError("本文ログは admin だけが閲覧できます")
        rows = await self._store.fetchall(
            "SELECT * FROM body_records WHERE task_id = ? AND expires_at > ? ORDER BY id",
            (task_id, _iso(self._clock())),
        )
        return [
            BodyRecord(
                id=r["id"],
                task_id=r["task_id"],
                principal=r["principal"],
                kind=r["kind"],
                content=r["content"],
                filename=r["filename"],
                blob_path=self._blob_dir / r["blob_path"] if r["blob_path"] else None,
                created_at=r["created_at"],
            )
            for r in rows
        ]

    async def purge_expired(self) -> int:
        """期限切れの行と添付を削除する。保存期間を短くした場合は、古い行にも適用する。"""
        now = self._clock()
        where = "expires_at <= ? OR created_at <= ?"
        params = (_iso(now), _iso(now - timedelta(days=self._retain_days)))
        async with self._store.transaction() as conn:
            async with conn.execute(
                f"SELECT blob_path FROM body_records WHERE {where}", params
            ) as cur:
                blobs = [r[0] for r in await cur.fetchall() if r[0]]
            # ファイルを先に消す(失敗したら行が残り、次回やり直せる)
            for name in blobs:
                (self._blob_dir / name).unlink(missing_ok=True)
            cur = await conn.execute(f"DELETE FROM body_records WHERE {where}", params)
            count = cur.rowcount
        if count:
            await self._store.fetchall("PRAGMA wal_checkpoint(TRUNCATE)")
        return count


async def run_purge_loop(
    purgers: Sequence[Callable[[], Awaitable[int]]], *, interval_sec: float = 3600
) -> None:
    """期限切れの削除を定期的に行う(アプリの組み立て時にタスクとして起動する)。"""
    while True:
        for purge in purgers:
            try:
                await purge()
            except Exception:
                logger.exception("期限切れの削除に失敗しました")
        await asyncio.sleep(interval_sec)
