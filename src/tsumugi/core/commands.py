"""制御コマンド(`/tg` の ai 以外)の処理(docs/DESIGN.md 6.3 節)。

権限は Dispatcher が `Authorizer.authorize` で確認してから呼ぶ。タスクの所有者の確認は
TaskQueue が行う。本文ログと監査ログは、実行した本人にだけ見えるように DM で返す。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from tsumugi.adapters.base import Adapter
from tsumugi.core.audit import AuditLog, mask_secrets
from tsumugi.core.auth import Authorizer
from tsumugi.core.bodylog import BodyLog
from tsumugi.core.llm.presets import PresetRegistry
from tsumugi.core.queue import Outcome, TaskQueue
from tsumugi.core.store.db import Store
from tsumugi.core.store.repos import HistoryRepo, SettingsRepo
from tsumugi.core.types import InboundMessage

_STATUS = {"running": "実行中", "awaiting_approval": "承認待ち", "queued": "待機中"}
_OUTCOMES: dict[Outcome, str] = {
    "not_found": "そのタスクはありません",
    "forbidden": "自分のタスクだけ操作できます",
    "wrong_state": "今の状態のタスクには、その操作はできません",
}
_AUDIT_LINES = 20
DEFAULT_PRESET_KEY = "default_preset"


class Commands:
    def __init__(
        self,
        *,
        auth: Authorizer,
        audit: AuditLog,
        bodylog: BodyLog,
        store: Store,
        queue: TaskQueue,
        history: HistoryRepo,
        settings: SettingsRepo,
        presets: PresetRegistry,
        on_restart: Callable[[], None],
    ) -> None:
        self._auth = auth
        self._audit = audit
        self._bodylog = bodylog
        self._store = store
        self._queue = queue
        self._history = history
        self._settings = settings
        self._presets = presets
        self._on_restart = on_restart
        self._handlers: dict[str, Callable[[Adapter, InboundMessage], Awaitable[str]]] = {
            "queue": self._show_queue,
            "cancel": self._cancel,
            "defer": self._defer,
            "kill": self._kill,
            "model": self._model,
            "history": self._clear_history,
            "bodylog": self._show_bodylog,
            "audit": self._show_audit,
            "restart": self._restart,
        }

    async def default_preset(self) -> str:
        stored = await self._settings.get("instance", DEFAULT_PRESET_KEY)
        # 設定からプリセットが消えていたら、設定ファイルの既定に戻す
        return stored if stored in self._presets.names() else self._presets.default

    async def run(self, adapter: Adapter, command: str, msg: InboundMessage) -> None:
        handler = self._handlers.get(command)
        text = "このコマンドはありません" if handler is None else await handler(adapter, msg)
        if len(text) > adapter.max_message_chars:
            text = text[: adapter.max_message_chars - 1] + "…"
        await adapter.send(msg.channel_id, text, thread_id=msg.thread_id)
        if command == "restart":
            self._on_restart()

    async def _show_queue(self, adapter: Adapter, msg: InboundMessage) -> str:
        jobs = self._queue.list_jobs()
        if not jobs:
            return "タスクはありません"
        return "\n".join(
            f"{j.id}  {_STATUS.get(j.status, j.status)}  "
            f"{self._auth.name_of(j.msg.principal) or j.msg.principal}  {j.preset}"
            for j in jobs
        )

    async def _cancel(self, adapter: Adapter, msg: InboundMessage) -> str:
        task_id = str(msg.args.get("task_id") or "")
        outcome = await self._queue.cancel(task_id, msg.principal)
        return "取り消しました" if outcome == "ok" else _OUTCOMES[outcome]

    async def _defer(self, adapter: Adapter, msg: InboundMessage) -> str:
        task_id = str(msg.args.get("task_id") or "")
        outcome = await self._queue.defer(task_id, msg.principal)
        return "待機列の末尾に移しました" if outcome == "ok" else _OUTCOMES[outcome]

    async def _kill(self, adapter: Adapter, msg: InboundMessage) -> str:
        killed = await self._queue.kill_running(msg.principal)
        return f"強制終了しました: {', '.join(killed)}" if killed else "実行中のタスクはありません"

    async def _config_changed(self, msg: InboundMessage, plain: dict[str, str]) -> None:
        await self._audit.record(
            "config_changed",
            principal=msg.principal,
            name=self._auth.name_of(msg.principal),
            platform=msg.platform,
            channel_id=msg.channel_id,
            status="success",
            plain=plain,
        )

    async def _model(self, adapter: Adapter, msg: InboundMessage) -> str:
        name = msg.args.get("preset")
        if not msg.args:
            current = await self.default_preset()
            listed = ", ".join(
                f"{n}(クラウド)" if self._presets.get(n).cloud else n for n in self._presets.names()
            )
            return f"既定のプリセット: {current}\n使えるプリセット: {listed}"
        if not isinstance(name, str) or name not in self._presets.names():
            return "そのプリセットはありません"
        await self._settings.set("instance", DEFAULT_PRESET_KEY, name, by=msg.principal)
        await self._config_changed(msg, {"default_preset": name})
        return f"既定のプリセットを {name} にしました"

    async def _clear_history(self, adapter: Adapter, msg: InboundMessage) -> str:
        if msg.args.get("action") != "clear":
            return "使い方: history clear"
        count = await self._history.clear(msg.principal)
        return f"自分の会話履歴を削除しました({count} 件)"

    async def _show_bodylog(self, adapter: Adapter, msg: InboundMessage) -> str:
        task_id = str(msg.args.get("task_id") or "")
        if not task_id:
            return "使い方: bodylog <task_id>"
        records = await self._bodylog.read(task_id, viewer=msg.principal)
        if not records:
            return "そのタスクの記録はありません"
        text = "\n\n".join(
            f"--- {r.created_at} {r.kind} {r.principal}\n{r.content or r.filename or ''}"
            for r in records
        )
        sent = await adapter.send_dm_file(
            msg.principal, f"bodylog-{records[0].task_id}.txt", text.encode("utf-8", "replace")
        )
        for index, record in enumerate(r for r in records if r.blob_path is not None):
            assert record.blob_path is not None
            if sent and record.blob_path.is_file():
                sent = await adapter.send_dm_file(
                    msg.principal,
                    f"{index}-{record.filename}",
                    record.blob_path.read_bytes(),
                )
        return "本文ログを DM に送りました" if sent else "DM を送れませんでした"

    async def _show_audit(self, adapter: Adapter, msg: InboundMessage) -> str:
        rows = await self._store.fetchall(
            "SELECT ts, event, principal, task_id, tool_name, level, status FROM audit_events"
            " ORDER BY id DESC LIMIT ?",
            (_AUDIT_LINES,),
        )
        lines = [
            " ".join(
                str(v)
                for v in (
                    r["ts"][:19],
                    r["event"],
                    r["principal"],
                    r["task_id"],
                    r["tool_name"],
                    None if r["level"] is None else f"L{r['level']}",
                    r["status"],
                )
                if v is not None
            )
            for r in reversed(rows)
        ]
        text = mask_secrets("\n".join(lines))
        sent = await adapter.send_dm_file(
            msg.principal, "audit.txt", text.encode("utf-8", "replace")
        )
        return "監査ログの直近の記録を DM に送りました" if sent else "DM を送れませんでした"

    async def _restart(self, adapter: Adapter, msg: InboundMessage) -> str:
        await self._config_changed(msg, {"action": "restart"})
        return "再起動します"
