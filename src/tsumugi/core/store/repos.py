"""会話履歴と、実行中に変えられる設定(docs/DESIGN.md 5.2 節、5.3 節)。"""

from __future__ import annotations

from datetime import UTC, datetime

from tsumugi.core.isolation import HistoryKey
from tsumugi.core.store.db import Store, uncancellable
from tsumugi.core.types import PrincipalId


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _storable(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


class HistoryRepo:
    """分離単位(`HistoryKey`)ごとの会話。保存するのは、指示と最終回答だけ。"""

    def __init__(self, store: Store, *, limit: int) -> None:
        self._store = store
        self._limit = limit
        self._generations: dict[PrincipalId, int] = {}

    def generation(self, principal: PrincipalId) -> int:
        """`clear` のたびに増える。実行中のタスクが、消した会話を書き戻さないようにする。"""
        return self._generations.get(principal, 0)

    async def get(self, key: HistoryKey) -> list[tuple[str, str]]:
        """古い順の (role, content)。上限の件数まで。"""
        rows = await self._store.fetchall(
            "SELECT m.role, m.content FROM messages m"
            " JOIN conversations c ON c.id = m.conversation_id"
            " WHERE c.isolation_key = ? ORDER BY m.id DESC LIMIT ?",
            (key.isolation_key, self._limit),
        )
        return [(r["role"], r["content"]) for r in reversed(rows)]

    async def append(
        self, key: HistoryKey, *, channel_id: str, user: str, reply: str, generation: int
    ) -> None:
        async def write() -> None:
            async with self._store.transaction() as conn:
                if generation != self.generation(key.principal):
                    return
                await conn.execute(
                    "INSERT OR IGNORE INTO conversations"
                    " (platform, channel_id, thread_id, principal, isolation_key)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (key.platform, channel_id, key.thread_id, key.principal, key.isolation_key),
                )
                async with conn.execute(
                    "SELECT id FROM conversations WHERE isolation_key = ?", (key.isolation_key,)
                ) as cur:
                    row = await cur.fetchone()
                assert row is not None
                for role, content in (("user", user), ("assistant", reply)):
                    await conn.execute(
                        "INSERT INTO messages (conversation_id, role, content, created_at)"
                        " VALUES (?, ?, ?, ?)",
                        (row[0], role, _storable(content), _now()),
                    )
                await conn.execute(
                    "DELETE FROM messages WHERE conversation_id = ? AND id NOT IN"
                    " (SELECT id FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?)",
                    (row[0], row[0], self._limit),
                )

        await uncancellable(write())

    async def clear(self, principal: PrincipalId) -> int:
        """そのユーザーの履歴を、すべての分離単位について削除し、削除した件数を返す。"""
        self._generations[principal] = self.generation(principal) + 1
        async with self._store.transaction() as conn:
            cur = await conn.execute(
                "DELETE FROM messages WHERE conversation_id IN"
                " (SELECT id FROM conversations WHERE principal = ?)",
                (principal,),
            )
            count = cur.rowcount
            await conn.execute("DELETE FROM conversations WHERE principal = ?", (principal,))
        return count


class SettingsRepo:
    def __init__(self, store: Store) -> None:
        self._store = store

    async def get(self, scope: str, key: str) -> str | None:
        row = await self._store.fetchone(
            "SELECT value FROM settings WHERE scope = ? AND key = ?", (scope, key)
        )
        return None if row is None else str(row["value"])

    async def set(self, scope: str, key: str, value: str, *, by: PrincipalId) -> None:
        async with self._store.transaction() as conn:
            await conn.execute(
                "INSERT INTO settings (scope, key, value, updated_by, updated_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (scope, key) DO UPDATE SET"
                " value = excluded.value, updated_by = excluded.updated_by,"
                " updated_at = excluded.updated_at",
                (scope, key, value, by, _now()),
            )
