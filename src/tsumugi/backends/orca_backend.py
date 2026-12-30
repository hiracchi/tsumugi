"""Orca の端末で Claude Code を動かす `AgentBackend`(端末型、Claude Code だけ)。

- Orca には、端末の作成、文字の送信、状態の読み取り、終了だけを使う。Run や worker は使わない。
- 状態と返事は、Claude Code のフックで受け取る。届いた内容は信用しない。
- 起動のコマンド、権限モード、フックは、ここで固定する。呼び出し側からは受け取らない。
- 自分が作って記録した端末だけを操作する。
- 承認や質問は知らせるだけで、許可や回答を返さない。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import sys
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import tsumugi
from tsumugi.backends import orca_hook, wire
from tsumugi.backends.orca_cli import (
    HANDLE_RE,
    TESTED_VERSIONS,
    OrcaCli,
    OrcaError,
    OrcaUnavailableError,
    OrcaUnclearError,
    Runner,
)
from tsumugi.core.hub.backend import (
    BackendError,
    BackendEvent,
    BackendOfflineError,
    Capabilities,
    ErrorReason,
    OutcomeUnknownError,
    PendingPrompt,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
    WorkState,
)

logger = logging.getLogger("tsumugi.hub_bridge")

PERMISSION_MODE = "default"
CAPABILITIES = Capabilities(
    approval="none",  # 承認は Orca の画面で答える。ここからは許可も拒否も返さない
    question=False,
    interrupt=False,
    stop=True,
    resume=False,
    log=False,
    event_stream=True,
)
_HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "Stop",
    # 確認の tool_use_id を知るためだけに使う。何も出力せず、許可の判断はしない
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "SessionEnd",
)
# 端末を作ったか分からないとき、一覧に出るまで待つ時間。これを過ぎるまで、記録は消さない
_TERMINAL_GRACE_SEC = 60.0
_MAX_SPOOL_BYTES = 2 * 1024 * 1024
_MAX_SPOOL_FILES = 200
_SPOOL_NAME_RE = re.compile(r"[0-9]{20}-[0-9]+\.json")
_EXTERNAL_ID_RE = re.compile(r"oc-[0-9a-f]{32}")
_ENDED: frozenset[str] = frozenset({"stopped", "failed"})
_UNSAFE_PATH_CHARS = frozenset("*?[]{}()!'\"\\\n\r")
# `allow_shell` でないときに使わせない、シェルを動かすツール
_SHELL_TOOLS = ("Bash", "Monitor")
_TRUST_PROMPT = "Trust this folder?"
_CONFIRM_MARKER = "esc to cancel"
_CONFIRM_TAIL_LINES = 15
_MAX_TRANSCRIPT_BYTES = 1024 * 1024
_MAX_TRANSCRIPT_PATH_CHARS = orca_hook.MAX_TRANSCRIPT_PATH_CHARS
_MAX_HANDLED_TOOL_USES = 50
_MAX_PENDING_PERMISSIONS = 50
_MAX_RECENT_TOOL_USES = 50
_MAX_ID_CHARS = 256
_MAX_TIMESTAMP_CHARS = 64
_MAX_CONTENT_ITEMS = 256
_MAX_MARKER_CHARS = 4096
_CLOCK_SKEW_NS = 1_000_000_000
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    external_id         TEXT PRIMARY KEY,
    request_id          TEXT NOT NULL UNIQUE,
    workspace_key       TEXT NOT NULL,
    claude_id           TEXT NOT NULL,
    handle              TEXT,
    state               TEXT NOT NULL,
    stop_requested      INTEGER NOT NULL DEFAULT 0,
    next_seq            INTEGER NOT NULL DEFAULT 1,
    started             INTEGER NOT NULL DEFAULT 0,
    prompt_digest       TEXT,
    submitted           TEXT,
    created_at          REAL NOT NULL,
    pending_permissions TEXT NOT NULL DEFAULT '[]',
    transcript_path     TEXT,
    handled_tool_uses   TEXT NOT NULL DEFAULT '[]',
    recent_tool_uses    TEXT NOT NULL DEFAULT '[]'
);
-- 返事の本文は、bot が取り込むまでの間だけ持つ
CREATE TABLE IF NOT EXISTS events (
    external_id TEXT NOT NULL,
    seq         INTEGER NOT NULL,
    state       TEXT NOT NULL,
    message     TEXT,
    prompt_id   TEXT,
    prompt_kind TEXT,
    prompt_text TEXT,
    note        TEXT,
    PRIMARY KEY (external_id, seq)
);
"""
_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("sessions", "pending_permissions", "TEXT NOT NULL DEFAULT '[]'"),
    ("sessions", "transcript_path", "TEXT"),
    ("sessions", "handled_tool_uses", "TEXT NOT NULL DEFAULT '[]'"),
    ("sessions", "recent_tool_uses", "TEXT NOT NULL DEFAULT '[]'"),
    ("events", "note", "TEXT"),
)


@dataclass(frozen=True)
class OrcaSettings:
    """ブリッジの設定から作る、起動の固定値。"""

    cli: Path
    claude: Path
    model: str
    worktree: str
    workspaces: dict[str, Path]
    state_dir: Path
    protected_paths: tuple[Path, ...]
    allow_shell: bool = False
    home: Path | None = None


class _StartFailed(OrcaError):
    """開始の準備や最初の指示が、期待どおりにならなかった。"""

    def __init__(self, reason: ErrorReason) -> None:
        super().__init__(reason)
        self.reason: ErrorReason = reason


def _reason_of(error: OrcaError) -> ErrorReason | None:
    if isinstance(error, _StartFailed):
        return error.reason
    if isinstance(error, OrcaUnavailableError):
        return "orca_unavailable"
    if isinstance(error, OrcaUnclearError):
        return "orca_unclear"
    return None


@dataclass(frozen=True)
class _PendingPermission:
    tool_name: str
    input_digest: str
    hook_ns: int
    # 空なら、対応する PreToolUse がなく、拒否の判定の対象にしない
    tool_use_id: str = ""


@dataclass(frozen=True)
class _ToolUse:
    """PreToolUse のフックで知った呼び出し。"""

    tool_use_id: str
    tool_name: str
    input_digest: str


@dataclass(frozen=True)
class _Row:
    external_id: str
    request_id: str
    workspace_key: str
    claude_id: str
    handle: str | None
    state: WorkState
    stop_requested: bool
    next_seq: int
    started: bool
    prompt_digest: str | None
    submitted: str | None
    created_at: float
    pending_permissions: tuple[_PendingPermission, ...] = ()
    transcript_path: str | None = None
    handled_tool_uses: tuple[str, ...] = ()
    recent_tool_uses: tuple[_ToolUse, ...] = ()


def _load_pending(raw: object) -> tuple[_PendingPermission, ...]:
    if not isinstance(raw, str):
        return ()
    try:
        items = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(items, list):
        return ()
    found: list[_PendingPermission] = []
    for item in items:
        if (
            isinstance(item, dict)
            and isinstance(item.get("tool_name"), str)
            and isinstance(item.get("input_digest"), str)
            and isinstance(item.get("hook_ns"), int)
            and not isinstance(item.get("hook_ns"), bool)
        ):
            tool_use_id = item.get("tool_use_id")
            found.append(
                _PendingPermission(
                    item["tool_name"],
                    item["input_digest"],
                    item["hook_ns"],
                    tool_use_id if isinstance(tool_use_id, str) else "",
                )
            )
    return tuple(found)


def _dump_pending(items: Iterable[_PendingPermission]) -> str:
    return json.dumps(
        [
            {
                "tool_name": item.tool_name,
                "input_digest": item.input_digest,
                "hook_ns": item.hook_ns,
                "tool_use_id": item.tool_use_id,
            }
            for item in items
        ],
        separators=(",", ":"),
    )


def _load_tool_uses(raw: object) -> tuple[_ToolUse, ...]:
    if not isinstance(raw, str):
        return ()
    try:
        items = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(items, list):
        return ()
    return tuple(
        _ToolUse(item["tool_use_id"], item["tool_name"], item["input_digest"])
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get("tool_use_id"), str)
        and isinstance(item.get("tool_name"), str)
        and isinstance(item.get("input_digest"), str)
    )


def _dump_tool_uses(items: Iterable[_ToolUse]) -> str:
    return json.dumps([item.__dict__ for item in items], separators=(",", ":"))


def _matching_tool_use_id(recent: tuple[_ToolUse, ...], tool_name: str, digest: str) -> str:
    """同じ道具と入力の、直近の PreToolUse の ID。なければ空。"""
    if not tool_name or not digest:
        return ""
    for call in reversed(recent):
        if call.tool_name == tool_name and call.input_digest == digest:
            return call.tool_use_id
    return ""


def _load_handled(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str):
        return ()
    try:
        items = json.loads(raw)
    except ValueError:
        return ()
    if not isinstance(items, list):
        return ()
    return tuple(item for item in items if isinstance(item, str))


def _parse_timestamp_ns(value: object) -> int | None:
    if not isinstance(value, str) or len(value) > _MAX_TIMESTAMP_CHARS:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    delta = parsed - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * 1_000_000_000 + delta.microseconds * 1_000


def _rejected_timestamp_ns(entry: dict[str, Any], tool_id: str) -> int | None:
    if entry.get("type") != "user":
        return None
    denial_kind = entry.get("toolDenialKind")
    use_result = entry.get("toolUseResult")
    rejected = (
        isinstance(denial_kind, str)
        and len(denial_kind) <= _MAX_ID_CHARS
        and denial_kind.startswith("user-rej")
    ) or use_result == "User rejected tool use"
    if not rejected:
        return None
    timestamp_ns = _parse_timestamp_ns(entry.get("timestamp"))
    if timestamp_ns is None:
        return None
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list) or len(content) > _MAX_CONTENT_ITEMS:
        return None
    has_result = any(
        isinstance(item, dict)
        and item.get("type") == "tool_result"
        and item.get("tool_use_id") == tool_id
        for item in content
    )
    return timestamp_ns if has_result else None


def _is_interrupted_entry(entry: dict[str, Any]) -> bool:
    if entry.get("type") != "user":
        return False
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list) or len(content) > _MAX_CONTENT_ITEMS:
        return False
    for item in content:
        if not isinstance(item, dict) or item.get("type") != "text":
            continue
        text = item.get("text")
        if (
            isinstance(text, str)
            and len(text) <= _MAX_MARKER_CHARS
            and text.startswith("[Request interrupted by user")
        ):
            return True
    return False


def _rejected_tool_use_ids(
    entries: list[dict[str, Any]],
    pending: tuple[_PendingPermission, ...],
    handled: frozenset[str],
) -> list[str]:
    """確認待ちのうち、利用者に拒否されて止まったと確かめられた tool_use の ID を返す。"""
    matched: list[str] = []
    for item in pending:
        tool_id = item.tool_use_id
        if not tool_id or tool_id in handled or tool_id in matched:
            continue
        for index, entry in enumerate(entries):
            rejected_ns = _rejected_timestamp_ns(entry, tool_id)
            if rejected_ns is None or rejected_ns + _CLOCK_SKEW_NS < item.hook_ns:
                continue
            tail = entries[index + 1 :]
            if any(_is_interrupted_entry(later) for later in tail) and not any(
                later.get("type") == "assistant" for later in tail
            ):
                matched.append(tool_id)
            break
    return matched


def _title(request_id: str) -> str:
    return f"hub-{request_id}"


def permission_rules(paths: Iterable[Path], tools: tuple[str, ...] = ("Read", "Edit")) -> list[str]:
    """`tools` を禁じる規則。`//` は、ファイルシステムの先頭からの指定。"""
    rules: list[str] = []
    for path in paths:
        text = os.fspath(path)
        for tool in tools:
            rules += [f"{tool}(/{text})", f"{tool}(/{text}/**)"]
    return rules


class OrcaBackend:
    name = wire.BACKEND_NAME

    def __init__(
        self,
        settings: OrcaSettings,
        *,
        runner: Runner | None = None,
        ready_timeout_sec: float = 14.0,
        submit_timeout_sec: float = 7.0,
        poll_sec: float = 0.2,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._s = settings
        self._cli = OrcaCli(settings.cli)
        self._run: Runner = runner or self._cli
        self._ready_timeout = ready_timeout_sec
        self._submit_timeout = submit_timeout_sec
        self._poll = poll_sec
        self._clock = clock
        # このプロセスで開始している途中の外部 ID。突き合わせの対象にしない
        self._starting: set[str] = set()
        self._root = settings.state_dir / "orca"
        for path in (self._root, self._root / "sessions", self._root / "spool"):
            path.mkdir(mode=0o700, exist_ok=True)
            path.chmod(0o700)
        database = settings.state_dir / "orca.db"
        self._db = sqlite3.connect(database, isolation_level=None)
        database.chmod(0o600)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA synchronous = FULL")
        self._db.executescript(_SCHEMA)
        for table, column, definition in _MIGRATIONS:
            columns = {
                r["name"] for r in self._db.execute(f"PRAGMA table_info({table})").fetchall()
            }
            if column not in columns:
                self._db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        self._locks: dict[str, asyncio.Lock] = {}
        for path in self._protected():
            if _UNSAFE_PATH_CHARS & set(os.fspath(path)):
                raise ValueError("保護するパスに、使えない文字があります")

    def close(self) -> None:
        self._db.close()

    async def check_version(self) -> None:
        """CLI の版を記録し、確かめていない版なら警告する。"""
        try:
            version = await self._cli.version()
        except OrcaError as e:
            logger.warning("Orca の版を確かめられません(%s)", e.code)
            return
        if version in TESTED_VERSIONS:
            logger.info("Orca の版: %s", version)
        else:
            logger.warning("確かめていない版の Orca です: %s", version)

    # ---- 起動の固定値 ----

    def _home(self) -> Path:
        return self._s.home if self._s.home is not None else Path.home()

    def _protected(self) -> list[Path]:
        """エージェントに読み書きさせない場所。"""
        home = self._home()
        return [
            self._s.state_dir,
            *self._s.protected_paths,
            # ブリッジとフックのコード
            Path(tsumugi.__file__).resolve().parent,
            # Orca を操作する鍵と、利用者の Claude Code の設定
            home / ".config" / "orca",
            home / ".claude" / "settings.json",
        ]

    def _read_only(self) -> list[Path]:
        """読めてもよいが、書き換えさせない場所(フックを動かす Python と、Claude Code 本体)。"""
        paths = {Path(sys.prefix), Path(sys.base_prefix), self._s.claude.resolve()}
        return sorted(p.resolve() for p in paths)

    def _settings_document(self, external_id: str) -> dict[str, Any]:
        hook = {
            "type": "command",
            "command": sys.executable,
            "args": [
                "-I",
                str(Path(orca_hook.__file__).resolve()),
                str(self._key_file(external_id)),
                str(self._spool(external_id)),
            ],
            "timeout": 10,
        }
        protected = self._protected()
        read_only = self._read_only()
        deny = permission_rules(protected) + permission_rules(read_only, ("Edit",))
        if not self._s.allow_shell:
            deny += _SHELL_TOOLS
        return {
            "permissions": {
                "deny": deny,
                "disableBypassPermissionsMode": "disable",
                "defaultMode": PERMISSION_MODE,
            },
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "autoAllowBashIfSandboxed": False,
                "allowUnsandboxedCommands": False,
                "filesystem": {
                    "denyRead": [str(p) for p in protected],
                    "denyWrite": [str(p) for p in (*protected, *read_only)],
                },
                "network": {"allowUnixSockets": [], "allowAllUnixSockets": False},
            },
            "disableAllHooks": False,
            "hooks": {event: [{"hooks": [hook]}] for event in _HOOK_EVENTS},
        }

    def _command(self, row: _Row) -> str:
        """端末のシェルに渡すコマンド。指示の本文は含めない。値は、すべてここと設定で決まる。"""
        argv = [
            str(self._s.claude),
            "--permission-mode",
            PERMISSION_MODE,
            "--model",
            self._s.model,
            "--session-id",
            row.claude_id,
            "--name",
            _title(row.request_id),
            "--settings",
            str(self._settings_file(row.external_id)),
            # 利用者や作業場所の設定にある許可の規則とフックを読まない
            "--setting-sources",
            "",
            "--strict-mcp-config",
            "--disable-slash-commands",
        ]
        if not self._s.allow_shell:
            # 複数の値を取る指定なので、後ろの引数を飲み込まないように 1 引数にする
            argv.append(f"--disallowedTools={','.join(_SHELL_TOOLS)}")
        workspace = self._s.workspaces[row.workspace_key]
        return f"cd -- {shlex.quote(str(workspace))} && exec {shlex.join(argv)}"

    def _key_file(self, external_id: str) -> Path:
        return self._root / "sessions" / f"{external_id}.key"

    def _settings_file(self, external_id: str) -> Path:
        return self._root / "sessions" / f"{external_id}.json"

    def _spool(self, external_id: str) -> Path:
        return self._root / "spool" / external_id

    def _write_private(self, path: Path, data: bytes) -> None:
        handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(handle, "wb") as out:
            out.write(data)

    def _prepare_files(self, external_id: str) -> None:
        self._spool(external_id).mkdir(mode=0o700)
        self._write_private(self._key_file(external_id), secrets.token_bytes(32))
        document = json.dumps(self._settings_document(external_id))
        self._write_private(self._settings_file(external_id), document.encode("utf-8"))

    def _remove_files(self, external_id: str) -> None:
        self._key_file(external_id).unlink(missing_ok=True)
        self._settings_file(external_id).unlink(missing_ok=True)
        shutil.rmtree(self._spool(external_id), ignore_errors=True)

    # ---- 記録 ----

    def _row(self, external_id: str) -> _Row | None:
        row = self._db.execute(
            "SELECT * FROM sessions WHERE external_id = ?", (external_id,)
        ).fetchone()
        if row is None:
            return None
        return _Row(
            external_id=row["external_id"],
            request_id=row["request_id"],
            workspace_key=row["workspace_key"],
            claude_id=row["claude_id"],
            handle=row["handle"],
            state=row["state"],
            stop_requested=bool(row["stop_requested"]),
            next_seq=row["next_seq"],
            started=bool(row["started"]),
            prompt_digest=row["prompt_digest"],
            submitted=row["submitted"],
            created_at=row["created_at"],
            pending_permissions=_load_pending(row["pending_permissions"]),
            transcript_path=row["transcript_path"],
            handled_tool_uses=_load_handled(row["handled_tool_uses"]),
            recent_tool_uses=_load_tool_uses(row["recent_tool_uses"]),
        )

    def _require(self, ref: SessionRef) -> _Row:
        row = None
        if ref.backend == self.name and _EXTERNAL_ID_RE.fullmatch(ref.external_id):
            row = self._row(ref.external_id)
        if row is None:
            raise UnknownSessionError("このブリッジが始めたセッションではありません")
        return row

    def _update(self, external_id: str, **values: object) -> None:
        columns = ", ".join(f"{name} = ?" for name in values)
        self._db.execute(
            f"UPDATE sessions SET {columns} WHERE external_id = ?",
            (*values.values(), external_id),
        )

    def _emit(
        self,
        external_id: str,
        state: WorkState,
        *,
        message: str | None = None,
        prompt: PendingPrompt | None = None,
        note: Literal["rejected"] | None = None,
    ) -> None:
        row = self._row(external_id)
        assert row is not None
        # 本文のない同じ状態は、繰り返さない
        if row.state == state and message is None and prompt is None and note is None:
            return
        self._db.execute(
            "INSERT INTO events (external_id, seq, state, message, prompt_id, prompt_kind,"
            " prompt_text, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                external_id,
                row.next_seq,
                state,
                message,
                None if prompt is None else prompt.prompt_id,
                None if prompt is None else prompt.kind,
                None if prompt is None else prompt.text,
                note,
            ),
        )
        self._update(external_id, state=state, next_seq=row.next_seq + 1)

    # ---- フックの取り込み ----

    def _read_spool(self, row: _Row) -> list[tuple[int, dict[str, Any]]]:
        """正しい鍵で署名され、このセッションのものだけを返す。読んだファイルは消す。"""
        spool = self._spool(row.external_id)
        try:
            names = sorted(n for n in os.listdir(spool) if _SPOOL_NAME_RE.fullmatch(n))
            key = self._key_file(row.external_id).read_bytes()
        except OSError:
            return []
        records: list[tuple[int, dict[str, Any]]] = []
        for name in names[:_MAX_SPOOL_FILES]:
            path = spool / name
            record = self._verify(path, key)
            path.unlink(missing_ok=True)
            if record is None or record.get("session_id") != row.claude_id:
                logger.warning("フックの内容を捨てました(形式か、署名か、セッションが違う)")
                continue
            records.append((int(name[:20]), record))
        return records

    @staticmethod
    def _verify(path: Path, key: bytes) -> dict[str, Any] | None:
        try:
            handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(handle, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                    return None
                raw = source.read(_MAX_SPOOL_BYTES + 1)
            if len(raw) > _MAX_SPOOL_BYTES:
                return None
            outer = json.loads(raw)
            payload = outer["p"].encode("ascii")
            expected = hmac.new(key, payload, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, outer["m"]):
                return None
            record = json.loads(payload)
        except OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError:
            return None
        if not isinstance(record, dict) or not all(isinstance(v, str) for v in record.values()):
            return None
        return record

    async def _ingest(self, external_id: str) -> None:
        row = self._row(external_id)
        if row is None or row.state in _ENDED:
            return
        for hook_ns, record in self._read_spool(row):
            row = self._row(external_id)
            assert row is not None
            if row.state in _ENDED:
                return
            mode = record.get("permission_mode")
            if mode is not None and mode != PERMISSION_MODE:
                logger.warning("権限モードが %s ではないため、停止します", PERMISSION_MODE)
                await self._end(row, "failed")
                return
            self._apply(row, record, hook_ns)

    def _apply(self, row: _Row, record: dict[str, Any], hook_ns: int) -> None:
        event = record.get("hook_event_name")
        external_id = row.external_id
        transcript_path = record.get("transcript_path")
        if (
            isinstance(transcript_path, str)
            and 0 < len(transcript_path) <= _MAX_TRANSCRIPT_PATH_CHARS
            and "\x00" not in transcript_path
            and transcript_path != row.transcript_path
        ):
            self._update(external_id, transcript_path=transcript_path)
        if event == "SessionStart":
            self._update(external_id, started=1)
        elif event == "UserPromptSubmit":
            # 包みの中身が送った指示と一致すれば、送ったとおりに受け取られたとする
            submitted = record.get("prompt_digest", "")
            sent = row.prompt_digest
            if sent is not None and record.get("unwrapped_digest") == sent:
                submitted = sent
            self._update(external_id, submitted=submitted, pending_permissions="[]")
            self._emit(external_id, "running")
        elif event == "Stop":
            self._update(external_id, pending_permissions="[]")
            message = record.get("message")
            self._emit(
                external_id, "idle", message=message[: wire.MAX_MESSAGE_CHARS] if message else None
            )
        elif event == "PreToolUse":
            # 記録するだけで、状態は変えない
            tool_use_id = record.get("tool_use_id", "")
            digest = record.get("input_digest", "")
            if 0 < len(tool_use_id) <= _MAX_ID_CHARS and digest:
                call = _ToolUse(tool_use_id, record.get("tool_name", "")[:80], digest)
                recent = [*row.recent_tool_uses, call][-_MAX_RECENT_TOOL_USES:]
                self._update(external_id, recent_tool_uses=_dump_tool_uses(recent))
        elif event == "PermissionRequest":
            tool = record.get("tool_name", "")[:80]
            digest = record.get("input_digest", "")
            tool_use_id = _matching_tool_use_id(row.recent_tool_uses, tool, digest)
            permission = _PendingPermission(tool, digest, hook_ns, tool_use_id)
            pending = [*row.pending_permissions, permission][-_MAX_PENDING_PERMISSIONS:]
            self._update(external_id, pending_permissions=_dump_pending(pending))
            question = tool == "AskUserQuestion"
            prompt = PendingPrompt(
                prompt_id=f"p-{row.next_seq}",
                kind="question" if question else "approval",
                text=tool,
                complete=False,
            )
            self._emit(
                external_id, "waiting_input" if question else "waiting_approval", prompt=prompt
            )
        elif event == "PostToolUse":
            self._update(external_id, pending_permissions="[]")
            if row.state in ("waiting_input", "waiting_approval"):
                self._emit(external_id, "running")
        elif event == "SessionEnd":
            self._update(external_id, pending_permissions="[]")
            self._emit(external_id, "stopped" if row.stop_requested else "failed")
            self._remove_files(external_id)

    def _read_transcript_tail(self, row: _Row) -> list[dict[str, Any]] | None:
        """transcript のパスを確かめ、末尾最大 1 MiB の JSON 行だけを返す。"""
        raw_path = row.transcript_path
        if (
            raw_path is None
            or not (0 < len(raw_path) <= _MAX_TRANSCRIPT_PATH_CHARS)
            or "\x00" in raw_path
        ):
            return None
        path = Path(raw_path)
        if not path.is_absolute() or ".." in path.parts or path.name != f"{row.claude_id}.jsonl":
            return None
        projects = self._home() / ".claude" / "projects"
        if not path.is_relative_to(projects):
            return None
        try:
            if any(p.is_symlink() for p in (path, *path.parents)):
                return None
            resolved = path.resolve(strict=True)
            projects_resolved = projects.resolve(strict=True)
            if not resolved.is_relative_to(projects_resolved):
                return None
            handle = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(handle, "rb") as source:
                info = os.fstat(source.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                    return None
                offset = max(0, info.st_size - _MAX_TRANSCRIPT_BYTES)
                if offset > 0:
                    os.lseek(source.fileno(), offset - 1, os.SEEK_SET)
                    chunk = source.read(_MAX_TRANSCRIPT_BYTES + 1)
                    newline = chunk.find(b"\n")
                    if newline < 0:
                        return []
                    raw = chunk[newline + 1 :]
                else:
                    raw = source.read(_MAX_TRANSCRIPT_BYTES)
        except OSError:
            return None
        entries: list[dict[str, Any]] = []
        for line in raw.splitlines():
            if not line.strip():
                continue
            try:
                entry = json.loads(line.decode("utf-8"))
            except UnicodeDecodeError, ValueError, RecursionError:
                continue
            if isinstance(entry, dict):
                entries.append(entry)
        return entries

    async def _check_rejection(self, external_id: str) -> None:
        """確認が端末で拒否されて止まったことを確かめられたときだけ、idle に戻す。"""
        row = self._row(external_id)
        if (
            row is None
            or row.handle is None
            or row.state not in ("waiting_approval", "waiting_input")
            or not row.pending_permissions
        ):
            return
        entries = self._read_transcript_tail(row)
        if not entries:
            return
        rejected_ids = _rejected_tool_use_ids(
            entries, row.pending_permissions, frozenset(row.handled_tool_uses)
        )
        if not rejected_ids:
            return
        if await self._screen_has_confirmation(row.handle) is not False:
            return
        handled = list(row.handled_tool_uses)
        for tool_id in rejected_ids:
            if tool_id not in handled:
                handled.append(tool_id)
        self._update(
            external_id,
            pending_permissions="[]",
            handled_tool_uses=json.dumps(handled[-_MAX_HANDLED_TOOL_USES:], separators=(",", ":")),
        )
        logger.info("確認が拒否されたため、指示待ちにします")
        self._emit(external_id, "idle", note="rejected")

    # ---- Orca の端末 ----

    async def _alive(self, handle: str) -> bool:
        """端末が動いているか。分からなければ OrcaError。"""
        try:
            result = await self._run(["terminal", "show", "--terminal", handle])
        except OrcaError as e:
            if e.code == "terminal_handle_stale":
                return False
            raise
        terminal = result.get("terminal")
        if not isinstance(terminal, dict) or not isinstance(terminal.get("connected"), bool):
            raise OrcaUnclearError("bad_output")
        return bool(terminal["connected"])

    async def _close_terminal(self, handle: str) -> None:
        """自分の端末を閉じ、終わったことを確かめる。確かめられなければ OrcaError。"""
        try:
            await self._run(["terminal", "close", "--terminal", handle, "--tab"])
        except OrcaError as e:
            if e.code != "terminal_handle_stale" and await self._alive(handle):
                raise
        if await self._alive(handle):
            raise OrcaUnclearError("still_running")

    async def _end(self, row: _Row, state: WorkState) -> None:
        """端末を閉じて、終わった状態にする。閉じられたことを確かめられなければ OrcaError。"""
        if row.handle is not None:
            await self._close_terminal(row.handle)
        self._emit(row.external_id, state)
        self._remove_files(row.external_id)

    async def _find_terminal(self, request_id: str) -> str | None:
        result = await self._run(["terminal", "list", "--limit", "200"])
        terminals = result.get("terminals")
        if not isinstance(terminals, list):
            raise OrcaUnclearError("bad_output")
        wanted = _title(request_id)
        for item in terminals:
            # 名前は、ほかのプロセスも付けられる。全体が一致するものだけを自分の端末とみなす
            if isinstance(item, dict) and item.get("title") == wanted:
                handle = item.get("handle")
                if isinstance(handle, str) and HANDLE_RE.fullmatch(handle):
                    return handle
        return None

    async def _screen_has_confirmation(self, handle: str) -> bool | None:
        """画面の末尾に確認の目印があるか。読めなければ None。内容は保存もログ出力もしない。"""
        try:
            result = await self._run(["terminal", "read", "--terminal", handle, "--screen"])
        except OrcaError:
            return None
        terminal = result.get("terminal")
        tail = terminal.get("tail") if isinstance(terminal, dict) else None
        if isinstance(tail, str):
            lines = tail.splitlines()
        elif isinstance(tail, list) and all(isinstance(line, str) for line in tail):
            lines = "\n".join(tail).splitlines()
        else:
            return None
        return any(_CONFIRM_MARKER in line.lower() for line in lines[-_CONFIRM_TAIL_LINES:])

    async def _not_ready_reason(self, handle: str) -> ErrorReason:
        """画面に信頼の確認が出ているかを見る。画面の内容は、保存もログ出力もしない。"""
        try:
            result = await self._run(["terminal", "read", "--terminal", handle, "--screen"])
        except OrcaError:
            return "not_ready"
        terminal = result.get("terminal")
        tail = terminal.get("tail") if isinstance(terminal, dict) else None
        if isinstance(tail, list):
            tail = "\n".join(line for line in tail if isinstance(line, str))
        if isinstance(tail, str) and _TRUST_PROMPT in tail:
            return "trust_prompt"
        return "not_ready"

    async def _wait(self, external_id: str, check: str) -> bool:
        """フックを取り込みながら、条件が満たされるのを待つ。"""
        timeout = self._ready_timeout if check == "started" else self._submit_timeout
        try:
            async with asyncio.timeout(timeout):
                while True:
                    await self._ingest(external_id)
                    row = self._row(external_id)
                    assert row is not None
                    if row.state in _ENDED:
                        return False
                    if check == "started" and row.started:
                        return True
                    if check == "submitted" and row.submitted is not None:
                        return bool(row.submitted == row.prompt_digest)
                    await asyncio.sleep(self._poll)
        except TimeoutError:
            return False

    async def _paste(self, row: _Row, text: str) -> None:
        """まとめての貼り付けで送る(Orca は、動いているエージェントには括弧付き貼り付けを使う)。"""
        assert row.handle is not None
        self._update(row.external_id, prompt_digest=orca_hook.prompt_digest(text), submitted=None)
        result = await self._run(
            ["terminal", "send", "--terminal", row.handle, f"--text={text}", "--enter"]
        )
        send = result.get("send")
        if not isinstance(send, dict) or send.get("accepted") is not True:
            raise OrcaUnclearError("not_accepted")

    # ---- AgentBackend ----

    async def capabilities(self) -> Capabilities:
        return CAPABILITIES

    async def start(
        self, *, workspace_key: str, agent: str | None, instruction: str, request_id: str
    ) -> SessionRef:
        if workspace_key not in self._s.workspaces:
            raise BackendError("使えない指定です", reason="unknown_workspace")
        if agent is not None:
            raise BackendError("使えない指定です")
        external_id = f"oc-{uuid.uuid4().hex}"
        # 記録を作る前から終わるまで、ほかの操作と突き合わせを待たせる
        self._starting.add(external_id)
        try:
            async with self._locks.setdefault(external_id, asyncio.Lock()):
                await self._start_locked(external_id, workspace_key, instruction, request_id)
        finally:
            self._starting.discard(external_id)
        return SessionRef(self.name, external_id)

    async def _start_locked(
        self, external_id: str, workspace_key: str, instruction: str, request_id: str
    ) -> None:
        try:
            # 端末を作る前に記録する(途中で落ちても、後で見つけられるように)
            self._db.execute(
                "INSERT INTO sessions (external_id, request_id, workspace_key, claude_id, state,"
                " created_at) VALUES (?, ?, ?, ?, 'starting', ?)",
                (external_id, request_id, workspace_key, str(uuid.uuid4()), self._clock()),
            )
        except sqlite3.IntegrityError as e:
            raise BackendError("この要求は、すでに実行しました") from e
        self._prepare_files(external_id)
        row = self._row(external_id)
        assert row is not None
        try:
            result = await self._run(
                [
                    "terminal",
                    "create",
                    "--worktree",
                    self._s.worktree,
                    "--title",
                    _title(request_id),
                    "--command",
                    self._command(row),
                ]
            )
            terminal = result.get("terminal")
            handle = terminal.get("handle") if isinstance(terminal, dict) else None
            if not isinstance(handle, str) or not HANDLE_RE.fullmatch(handle):
                raise OrcaUnclearError("bad_output")
        except OrcaUnavailableError as e:
            self._forget(external_id)
            raise BackendOfflineError("Orca を呼べません", reason="orca_unavailable") from e
        except OrcaUnclearError as e:
            # 作られたかもしれないので、記録は残す(名前で後から見つける)
            raise OutcomeUnknownError("端末を作れたか分かりません", reason="orca_unclear") from e
        except OrcaError as e:
            self._forget(external_id)
            raise BackendError(
                f"端末を作れません({e.code})", reason="terminal_create_failed"
            ) from e
        self._update(external_id, handle=handle)
        await self._start_turn(external_id, instruction)

    async def _start_turn(self, external_id: str, instruction: str) -> None:
        """準備を待って最初の指示を送る。できなければ端末を閉じて、実行していないことにする。"""
        try:
            if not await self._wait(external_id, "started"):
                row = self._row(external_id)
                assert row is not None
                assert row.handle is not None
                # 端末を閉じる前に、画面を確かめる
                reason = await self._not_ready_reason(row.handle)
                logger.warning("準備ができません(reason=%s)", reason)
                raise _StartFailed(reason)
            row = self._row(external_id)
            assert row is not None
            await self._paste(row, instruction)
            if not await self._wait(external_id, "submitted"):
                row = self._row(external_id)
                assert row is not None
                mismatch = row.submitted is not None and row.submitted != row.prompt_digest
                raise _StartFailed("input_mismatch" if mismatch else "not_submitted")
        except OrcaError as e:
            row = self._row(external_id)
            assert row is not None
            try:
                await self._end(row, "failed")
            except OrcaError as close_error:
                raise OutcomeUnknownError(
                    "端末を閉じられたか分かりません", reason=_reason_of(e)
                ) from close_error
            self._forget(external_id)
            raise BackendError(f"開始できませんでした({e.code})", reason=_reason_of(e)) from e

    def _forget(self, external_id: str) -> None:
        self._remove_files(external_id)
        self._db.execute("DELETE FROM events WHERE external_id = ?", (external_id,))
        self._db.execute("DELETE FROM sessions WHERE external_id = ?", (external_id,))

    async def send(self, ref: SessionRef, text: str, *, request_id: str) -> None:
        row = self._require(ref)
        async with self._locks.setdefault(row.external_id, asyncio.Lock()):
            await self._ingest(row.external_id)
            await self._check_rejection(row.external_id)
            row = self._require(ref)
            # 承認の画面などに文字が入ると、許可になりうる。指示待ちのときだけ送る
            if row.state != "idle" or row.handle is None:
                raise BackendError("指示待ちではありません", reason="not_idle")
            try:
                if not await self._alive(row.handle):
                    raise BackendError("端末がありません", reason="terminal_missing")
            except OrcaUnavailableError as e:
                raise BackendOfflineError("Orca を呼べません", reason="orca_unavailable") from e
            except OrcaUnclearError as e:
                raise OutcomeUnknownError("送れたか分かりません", reason="orca_unclear") from e
            except OrcaError as e:
                raise BackendError(f"送れません({e.code})") from e
            confirmation = await self._screen_has_confirmation(row.handle)
            if confirmation is None:
                raise BackendError("画面を確認できません", reason="orca_unclear")
            if confirmation:
                raise BackendError("指示待ちではありません", reason="not_idle")
            try:
                await self._paste(row, text)
            except OrcaUnavailableError as e:
                raise BackendOfflineError("Orca を呼べません", reason="orca_unavailable") from e
            except OrcaUnclearError as e:
                raise OutcomeUnknownError("送れたか分かりません", reason="orca_unclear") from e
            except OrcaError as e:
                raise BackendError(f"送れません({e.code})") from e
            if not await self._wait(row.external_id, "submitted"):
                current = self._require(ref)
                mismatch = (
                    current.submitted is not None and current.submitted != current.prompt_digest
                )
                reason: ErrorReason = "input_mismatch" if mismatch else "not_submitted"
                if current.submitted is not None and current.state not in _ENDED:
                    # 途中で確定するなど、送った内容と違う形で受け取られた
                    logger.warning("送った内容と違う入力になったため、停止します")
                    try:
                        await self._end(current, "failed")
                    except OrcaError as e:
                        raise OutcomeUnknownError("停止できたか分かりません", reason=reason) from e
                raise OutcomeUnknownError("受け取られたか分かりません", reason=reason)

    async def answer(self, ref: SessionRef, prompt_id: str, text: str) -> None:
        raise UnsupportedOperationError("質問には Orca の画面で答えてください")

    async def decide(self, ref: SessionRef, prompt_id: str, *, allow: bool) -> None:
        raise UnsupportedOperationError("承認は Orca の画面で答えてください")

    async def interrupt(self, ref: SessionRef) -> None:
        raise UnsupportedOperationError("中断には対応していません")

    async def stop(self, ref: SessionRef) -> None:
        row = self._require(ref)
        async with self._locks.setdefault(row.external_id, asyncio.Lock()):
            row = self._require(ref)
            if row.state in _ENDED:
                return
            self._update(row.external_id, stop_requested=1)
            try:
                if row.handle is None:
                    handle = await self._find_terminal(row.request_id)
                    if handle is None and not self._grace_over(row):
                        raise OutcomeUnknownError(
                            "端末がまだ見つからないため、停止できません", reason="terminal_missing"
                        )
                    row = _replace_handle(row, handle)
                await self._end(row, "stopped")
            except OrcaUnavailableError as e:
                raise BackendOfflineError("Orca を呼べません", reason="orca_unavailable") from e
            except OrcaError as e:
                raise OutcomeUnknownError("停止できたか分かりません", reason=_reason_of(e)) from e

    async def resume(self, ref: SessionRef, *, request_id: str) -> SessionRef:
        raise UnsupportedOperationError("再開には対応していません")

    async def _refresh(self, ref: SessionRef) -> _Row:
        row = self._require(ref)
        async with self._locks.setdefault(row.external_id, asyncio.Lock()):
            await self._ingest(row.external_id)
            await self._check_rejection(row.external_id)
            row = self._require(ref)
            if row.state in _ENDED or row.handle is None:
                return row
            try:
                alive = await self._alive(row.handle)
            except OrcaUnavailableError as e:
                raise BackendOfflineError("Orca を呼べません", reason="orca_unavailable") from e
            except OrcaError as e:
                raise BackendError("端末の状態を読めません", reason=_reason_of(e)) from e
            if not alive:
                # 終わる直前のフックが残っていれば、先に取り込む
                await self._ingest(row.external_id)
                row = self._require(ref)
                if row.state not in _ENDED:
                    self._emit(row.external_id, "stopped" if row.stop_requested else "failed")
                    self._remove_files(row.external_id)
            return self._require(ref)

    async def status(self, ref: SessionRef) -> BackendEvent:
        row = await self._refresh(ref)
        return BackendEvent(cursor=_cursor(row.next_seq - 1), state=row.state)

    async def events(self, ref: SessionRef, *, after: str | None) -> AsyncIterator[BackendEvent]:
        row = await self._refresh(ref)
        start = 0
        if after is not None:
            if not after.isdigit() or int(after) >= row.next_seq:
                raise BackendError("知らない cursor です")
            start = int(after)
            # 取り込み済みの分は、本文ごと消す
            self._db.execute(
                "DELETE FROM events WHERE external_id = ? AND seq <= ?", (row.external_id, start)
            )
        rows = self._db.execute(
            "SELECT * FROM events WHERE external_id = ? AND seq > ? ORDER BY seq",
            (row.external_id, start),
        ).fetchall()
        for item in rows:
            prompt = None
            if item["prompt_id"] is not None:
                prompt = PendingPrompt(
                    item["prompt_id"], item["prompt_kind"], item["prompt_text"], complete=False
                )
            note: Literal["rejected"] | None = "rejected" if item["note"] == "rejected" else None
            yield BackendEvent(
                _cursor(item["seq"]), item["state"], item["message"], prompt, note=note
            )

    async def read_log(self, ref: SessionRef, *, limit: int) -> str:
        raise UnsupportedOperationError("ログの取得には対応していません")

    # ---- ブリッジの台帳との突き合わせ ----

    def _grace_over(self, row: _Row) -> bool:
        return self._clock() - row.created_at > _TERMINAL_GRACE_SEC

    async def started_sessions(self) -> list[tuple[str, str]]:
        """自分が始めて、まだ終わっていないセッションの (外部 ID, 作業場所のキー)。

        このプロセスで開始している途中のものは含めない。開始の途中で落ちて端末の記録がないものは、
        端末の名前(request_id を含む)で探す。見つからなくても、しばらくは記録を残す。
        """
        ids = [r[0] for r in self._db.execute("SELECT external_id FROM sessions").fetchall()]
        found: list[tuple[str, str]] = []
        for external_id in ids:
            if external_id in self._starting:
                continue
            row = self._row(external_id)
            if row is None or row.state in _ENDED:
                continue
            # 端末の記録がある行は、待たない(指示を送っている間に、開始を止めないように)
            if row.handle is None and not await self._locate(external_id):
                continue
            found.append((external_id, row.workspace_key))
        return found

    async def _locate(self, external_id: str) -> bool:
        """端末の記録がないセッションの端末を探して記録する。見つかれば True。"""
        async with self._locks.setdefault(external_id, asyncio.Lock()):
            row = self._row(external_id)
            if row is None or row.state in _ENDED:
                return False
            if row.handle is not None:
                return True
            try:
                handle = await self._find_terminal(row.request_id)
            except OrcaError as e:
                logger.warning("端末を探せません(%s)", e.code)
                return False
            if handle is None:
                if self._grace_over(row):
                    self._forget(external_id)
                return False
            self._update(external_id, handle=handle)
            logger.info("開始の途中だったセッションを見つけました")
            return True


def _cursor(seq: int) -> str:
    return f"{seq:012d}"


def _replace_handle(row: _Row, handle: str | None) -> _Row:
    return _Row(**{**row.__dict__, "handle": handle})


__all__ = ["CAPABILITIES", "OrcaBackend", "OrcaSettings", "permission_rules"]
