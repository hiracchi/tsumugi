"""監査ログ(層 1: 長期、追記専用、ハッシュチェーン)の最小実装(docs/DESIGN.md 4.4 節)。

- 本文は残さない。**対象を示すもの**(パス、URL、コマンド、検索クエリ)は `plain` に平文で、
  **本文類**(人の入力、LLM の回答、書き込む内容、実行するコード)は `hashed` に HMAC-SHA256 で残す。
- 各行に `prev_hash` を持たせ、`hash = SHA256(prev_hash || 行の正規化した内容)` とする。
  途中の行の改ざん・削除・並べ替えを検出できる。末尾の切り詰めは、`head_hash()` を外部へ
  定期的に出力して照合する(M3 で実装)。
- 期限を過ぎた行を整理するときは、削除した最後の行のハッシュをチェックポイントに残す。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from tsumugi.core.store.db import Store, uncancellable
from tsumugi.core.types import ToolCall

GENESIS_HASH = "0" * 64
MIN_HMAC_KEY_BYTES = 16

EVENTS: frozenset[str] = frozenset(
    {
        "access_denied",
        "task_submitted",
        "tool_call",
        "approval_requested",
        "approval_granted",
        "approval_denied",
        "approval_timeout",
        "approval_unavailable",
        "task_cancelled",
        "config_changed",
        "llm_preset_used",
        "cloud_llm_approved",
        "bodylog_viewed",
        "hub_session_started",
        "hub_instruction",
        "hub_session_stopped",
        "hub_access_denied",
    }
)

MASK = "[MASKED]"
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[MNO][A-Za-z\d_-]{23,25}\.[\w-]{6}\.[\w-]{27,}"),  # Discord トークン
    re.compile(r"xox[abprs]-[0-9A-Za-z-]{10,}"),  # Slack
    re.compile(r"AIza[0-9A-Za-z_-]{35}"),  # Google API キー
    re.compile(r"(?<![\w-])sk-[A-Za-z0-9_-]{20,}"),  # sk- 形式の API キー
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"(?i)\b((?:token|password|passwd|secret|api[_-]?key)\s*[=:]\s*)[^\s&'\"]+"),
)
_URL_USERINFO = re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)")


def _printable(text: str | None) -> str | None:
    """対になっていないサロゲートは保存もハッシュもできないので、`\\udxxx` の表記にする。"""
    if text is None:
        return None
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def mask_secrets(text: str) -> str:
    """既知の秘密のパターンをマスクする。"""
    text = _URL_USERINFO.sub(MASK, text)
    for pat in _SECRET_PATTERNS:
        text = pat.sub(lambda m: m.group(1) + MASK, text) if pat.groups else pat.sub(MASK, text)
    return text


def _mask_value(value: Any) -> Any:
    if isinstance(value, str):
        return _printable(mask_secrets(value))
    if isinstance(value, dict):
        return {_printable(str(k)): _mask_value(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_mask_value(v) for v in value]
    return value


# 監査ログに平文で残してよい引数(対象を示すもの)。ここにないものはハッシュだけを残す
_PLAIN_ARGS: dict[str, frozenset[str]] = {
    "filesystem": frozenset({"path", "source", "destination", "pattern"}),
    "fetch": frozenset({"url"}),
    "duckduckgo": frozenset({"query"}),
    "wikipedia": frozenset({"query", "title"}),
    "ssh": frozenset({"command", "host"}),
    "sftp": frozenset({"host", "path", "remote_path", "local_path"}),
    # 指示の本文(instruction)は平文にしない
    "hub": frozenset({"backend", "agent", "workspace", "session_id", "external_id", "thread_id"}),
}
MAX_PLAIN_CHARS = 4096


def split_tool_args(call: ToolCall) -> tuple[dict[str, Any], dict[str, bytes | str]]:
    """ツールの引数を、(平文で残す対象, ハッシュで残すもの) に分ける(4.4 節)。

    ハッシュには引数全体を入れるので、切り詰めた平文や本文も照合できる。
    """
    keys = _PLAIN_ARGS.get(call.server, frozenset())
    plain: dict[str, Any] = {
        # 切り詰めの境界にまたがる秘密が残らないように、マスクしてから切る
        k: mask_secrets(v)[:MAX_PLAIN_CHARS]
        for k, v in call.arguments.items()
        if k in keys and isinstance(v, str)
    }
    text = json.dumps(call.arguments, sort_keys=True, ensure_ascii=False, default=repr)
    return plain, {"arguments": text.encode("utf-8", "backslashreplace")}


def _canonical(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_hash(prev_hash: str, row: dict[str, Any]) -> str:
    """`SHA256(prev_hash || 行の正規化した内容)`。"""
    payload = prev_hash.encode("ascii") + _canonical(row).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


_HASHED_COLUMNS = (
    "ts",
    "event",
    "principal",
    "platform",
    "channel_id",
    "task_id",
    "tool_name",
    "level",
    "approver",
    "status",
    "detail_json",
)


@dataclass(frozen=True)
class VerifyReport:
    ok: bool
    checked: int
    head_hash: str
    error: str | None = None
    bad_id: int | None = None

    def __bool__(self) -> bool:
        return self.ok


def _utcnow() -> datetime:
    return datetime.now(UTC)


class AuditLog:
    def __init__(
        self,
        store: Store,
        *,
        instance: str,
        hmac_key: bytes,
        retain_days: int = 365,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if len(hmac_key) < MIN_HMAC_KEY_BYTES:
            raise ValueError(f"HMAC 鍵は {MIN_HMAC_KEY_BYTES} バイト以上にしてください")
        self._store = store
        self._instance = instance
        self._key = hmac_key
        self._retain_days = retain_days
        self._clock = clock

    def hmac_hex(self, value: bytes | str) -> str:
        data = value.encode("utf-8", "surrogatepass") if isinstance(value, str) else value
        return hmac.new(self._key, data, hashlib.sha256).hexdigest()

    async def _last_hash(self, conn: Any) -> str:
        async with conn.execute("SELECT hash FROM audit_events ORDER BY id DESC LIMIT 1") as cur:
            row = await cur.fetchone()
        if row is not None:
            return str(row[0])
        async with conn.execute(
            "SELECT last_hash FROM audit_checkpoints ORDER BY purged_until DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        return str(row[0]) if row is not None else GENESIS_HASH

    async def record(
        self,
        event: str,
        *,
        principal: str | None = None,
        name: str | None = None,
        platform: str | None = None,
        channel_id: str | None = None,
        task_id: str | None = None,
        tool: str | None = None,
        level: int | None = None,
        approver: str | None = None,
        status: str | None = None,
        duration_ms: int | None = None,
        plain: dict[str, Any] | None = None,
        hashed: dict[str, bytes | str] | None = None,
    ) -> int:
        """監査イベントを 1 行追記し、その id を返す。

        `plain` には対象を示すもの(パス、URL、コマンド、クエリ)だけを、`hashed` には本文類を渡す。
        `plain` の文字列は、既知の秘密のパターンをマスクして保存する。
        """
        if event not in EVENTS:
            raise ValueError(f"未知の監査イベントです: {event!r}")
        if level is not None and not 0 <= int(level) <= 4:
            raise ValueError(f"承認レベルは 0〜4 です: {level!r}")
        principal, platform, channel_id = map(_printable, (principal, platform, channel_id))
        task_id, tool, approver, status, name = map(
            _printable, (task_id, tool, approver, status, name)
        )
        detail: dict[str, Any] = {
            "instance": self._instance,
            "plain": _mask_value(plain or {}),
            "hashed": {_printable(k): self.hmac_hex(v) for k, v in (hashed or {}).items()},
        }
        if name is not None:
            detail["name"] = name
        if duration_ms is not None:
            detail["duration_ms"] = duration_ms
        row: dict[str, Any] = {
            "ts": self._clock().astimezone(UTC).isoformat(timespec="microseconds"),
            "event": event,
            "principal": principal,
            "platform": platform,
            "channel_id": channel_id,
            "task_id": task_id,
            "tool_name": tool,
            "level": None if level is None else int(level),
            "approver": approver,
            "status": status,
            "detail_json": _canonical(detail),
        }

        async def insert() -> int:
            async with self._store.transaction() as conn:
                prev = await self._last_hash(conn)
                digest = compute_hash(prev, row)
                cur = await conn.execute(
                    "INSERT INTO audit_events (ts, event, principal, platform, channel_id, task_id,"
                    " tool_name, level, approver, detail_json, status, prev_hash, hash)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row["ts"],
                        event,
                        principal,
                        platform,
                        channel_id,
                        task_id,
                        tool,
                        row["level"],
                        approver,
                        row["detail_json"],
                        status,
                        prev,
                        digest,
                    ),
                )
                return int(cur.lastrowid or 0)

        # 取り消しのタイミングで記録が欠けないようにする
        return await uncancellable(insert())

    async def head_hash(self) -> str:
        """チェーンの先頭(最新)のハッシュ。外部へ定期的に出力して、DB ごとの差し替えを検知する。"""
        async with self._store.transaction() as conn:
            return await self._last_hash(conn)

    async def verify_report(self) -> VerifyReport:
        """チェーン全体を検証する。最初に見つけた不整合を報告する。"""
        # チェックポイントと行を同じ時点で読む(間に追記や整理が入っても、誤判定しない)
        async with self._store.read_transaction():
            cp = await self._store.fetchone(
                "SELECT purged_until, last_hash FROM audit_checkpoints"
                " ORDER BY purged_until DESC LIMIT 1"
            )
            rows = await self._store.fetchall("SELECT * FROM audit_events ORDER BY id")
        expected_prev = str(cp["last_hash"]) if cp is not None else GENESIS_HASH
        checked = 0
        for r in rows:
            rid = int(r["id"])
            if r["prev_hash"] != expected_prev:
                return VerifyReport(
                    False, checked, expected_prev, f"id={rid}: prev_hash が一致しません", rid
                )
            digest = compute_hash(r["prev_hash"], {c: r[c] for c in _HASHED_COLUMNS})
            if digest != r["hash"]:
                return VerifyReport(
                    False, checked, expected_prev, f"id={rid}: 内容がハッシュと一致しません", rid
                )
            expected_prev = digest
            checked += 1
        return VerifyReport(True, checked, expected_prev)

    async def verify(self) -> bool:
        return (await self.verify_report()).ok

    async def purge_expired(self) -> int:
        """保存期間を過ぎた行(先頭から連続する分)を削除し、チェックポイントを残す。削除した行数を返す。"""
        now = self._clock().astimezone(UTC)
        cutoff = (now - timedelta(days=self._retain_days)).isoformat(timespec="microseconds")
        async with self._store.transaction() as conn:
            async with conn.execute(
                "SELECT MIN(id) FROM audit_events WHERE ts >= ?", (cutoff,)
            ) as cur:
                first_keep = (await cur.fetchone() or (None,))[0]
            params: tuple[Any, ...]
            if first_keep is None:
                where, params = "1 = 1", ()
            else:
                where, params = "id < ?", (first_keep,)
            async with conn.execute(
                f"SELECT id, hash FROM audit_events WHERE {where} ORDER BY id DESC LIMIT 1",
                params,
            ) as cur:
                last = await cur.fetchone()
            if last is None:
                return 0
            await conn.execute(
                "INSERT INTO audit_checkpoints (purged_until, last_hash, created_at)"
                " VALUES (?, ?, ?)",
                (last["id"], last["hash"], now.isoformat(timespec="microseconds")),
            )
            cur = await conn.execute(f"DELETE FROM audit_events WHERE {where}", params)
            return cur.rowcount
