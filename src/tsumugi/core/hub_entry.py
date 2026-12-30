"""Agent Hub のチャット側の入口(docs/AGENT_HUB.md 3 節、5.4 節)。

`/tg agent`、Hub のスレッドへの投稿、外部の状態の変化の投稿を扱う。外部への操作は、必ず
`HubService` を通す(バックエンドは持たない)。外部の文章は信用せず、投稿する前に無害化する。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Coroutine, Mapping
from typing import Any

from tsumugi.adapters.base import HubAdapter
from tsumugi.core.approval import visible
from tsumugi.core.audit import mask_secrets
from tsumugi.core.hub import (
    BackendError,
    ErrorReason,
    HubAccessDeniedError,
    HubCaller,
    HubError,
    HubNotApprovedError,
    HubService,
    HubUpdate,
    OutcomeUnknownError,
    SessionInfo,
    SessionOfflineError,
    StartSpec,
    WorkState,
)
from tsumugi.core.types import InboundMessage

logger = logging.getLogger(__name__)

ACCEPTED_EMOJI = "👀"
# 返事の添付の上限。これより長い分は捨てる(全文は本文ログに残る)
MAX_REPLY_CHARS = 200_000
_DRAIN_TIMEOUT = 5.0

_STATE_LABELS: dict[WorkState, str] = {
    "starting": "起動中",
    "running": "実行中",
    "waiting_input": "質問待ち",
    "waiting_approval": "承認待ち",
    "idle": "指示待ち",
    "failed": "失敗",
    "stopped": "停止",
    "unknown": "不明",
}
# 変わったら知らせる状態
_NOTICES: dict[WorkState, str] = {
    "idle": "完了しました。続きの指示は、このスレッドに投稿してください。",
    "waiting_input": "質問が届いています。Orca の画面で答えてください。",
    "waiting_approval": "承認待ちです。Orca の画面で内容を確認して答えてください。",
    "failed": "失敗しました。詳しくは Orca の画面で確認してください。",
    "stopped": "停止しました。",
}
_REJECTED_NOTICE = (
    "承認されなかったので、作業を止めて次の指示を待っています。"
    "続きはこのスレッドに投稿してください。"
)
_UNKNOWN_OUTCOME = (
    "結果が分かりません。自動で再実行はしません。Orca の画面を確かめてから、"
    "必要なら `/tg agent close` でセッションを閉じてください。"
)
# 理由コードから選ぶ文。外部の文章は使わない
_REASONS: dict[ErrorReason, str] = {
    "trust_prompt": (
        "信頼の確認が出ている可能性があります。"
        "作業場所を Claude Code で一度開いて確認してください。"
    ),
    "not_ready": "エージェントの準備ができませんでした。Orca の画面を確かめてください。",
    "not_submitted": "指示が受け取られたことを確認できませんでした。",
    "input_mismatch": "指示が、送った内容と違う形で受け取られました。",
    "terminal_create_failed": "Orca で端末を作れませんでした。",
    "terminal_missing": "Orca の端末が見つかりません。",
    "orca_unavailable": "Orca を呼び出せません。Orca が動いているか確かめてください。",
    "orca_unclear": "Orca の応答を確認できませんでした。",
    "not_idle": "エージェントが指示待ちではありません。",
    "session_limit": "同時に開けるセッションの上限に達しています。",
    "unknown_workspace": "この作業場所は、ブリッジに設定されていません。",
    "rate_limited": "要求が多すぎます。少し待ってください。",
    "unauthorized": "ブリッジの認証に失敗しました。トークンの設定を確かめてください。",
    "busy": "ブリッジが混み合っています。少し待ってください。",
}


def safe_external(text: str) -> str:
    """外部の文章を投稿できる形にする。秘密の形を伏せ、制御文字や書式文字を見える形にする。

    メンションと埋め込みは `Adapter` が無効にする。命令としては解釈しない。
    """
    return visible(mask_secrets(text))


def describe_error(error: BaseException) -> str:
    """利用者に返す文。外部のエラー文は載せない。"""
    reason = error.reason if isinstance(error, BackendError) else None
    detail = "" if reason is None else _REASONS.get(reason, "")
    if isinstance(error, OutcomeUnknownError):
        return _UNKNOWN_OUTCOME + detail
    if isinstance(error, HubNotApprovedError):
        return "承認されなかったため、実行しませんでした。"
    if isinstance(error, HubError):
        return safe_external(str(error))
    if isinstance(error, BackendError):
        return "外部の接続先で失敗しました。" + detail
    return "処理に失敗しました。"


class HubEntry:
    def __init__(
        self,
        service: HubService,
        adapters: Mapping[str, HubAdapter],
        *,
        reply_denied: bool = False,
    ) -> None:
        self._service = service
        self._adapters = adapters
        # 権限のない人に返事をするか(設定の `auth.deny_response` に合わせる)
        self._reply_denied = reply_denied
        self._loop_task: asyncio.Task[None] | None = None
        self._consumer: asyncio.Task[None] | None = None
        self._operations: set[asyncio.Task[None]] = set()
        # 直近に知らせた状態。同じ状態を繰り返し投稿しない
        self._noticed: dict[str, WorkState] = {}
        # 起動時の突き合わせが終わった(成功、失敗を問わない)
        self.ready = asyncio.Event()

    # ---- 起動と終了 ----

    async def start(self, *, interval_sec: float = 5.0) -> None:
        self._consumer = asyncio.create_task(self._consume())
        self._loop_task = asyncio.create_task(self._run(interval_sec))

    async def _run(self, interval_sec: float) -> None:
        try:
            # 再起動の前の状態を覚えておき、変わったものだけを知らせる
            for info in await self._service.sessions_for_delivery():
                self._noticed[info.id] = info.state
        except Exception as e:
            logger.warning("Hub のセッションを読めません(%s)", type(e).__name__)
        try:
            await self._service.recover()
        except Exception as e:
            logger.warning("Hub の突き合わせに失敗しました(%s)", type(e).__name__)
        self.ready.set()
        await self._service.run(interval_sec=interval_sec)

    async def stop(self) -> None:
        """外部の作業は止めずに終わる。取り込み済みの変化は、投稿してから止める。"""
        tasks = [t for t in (self._loop_task, *self._operations) if t is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if self._consumer is not None:
            try:
                async with asyncio.timeout(_DRAIN_TIMEOUT):
                    await self._service.updates.join()
            except TimeoutError:
                logger.warning("Hub の投稿を終えられませんでした")
            self._consumer.cancel()
            await asyncio.gather(self._consumer, return_exceptions=True)
        self._loop_task = self._consumer = None

    async def drain(self) -> None:
        """実行中の操作と、たまっている投稿が終わるまで待つ(テスト用)。"""
        while self._operations:
            await asyncio.wait(set(self._operations))
        if self._consumer is not None:
            await self._service.updates.join()

    # ---- 投稿 ----

    async def _post(
        self, adapter: HubAdapter, channel_id: str, thread_id: str | None, text: str
    ) -> None:
        """投稿の失敗で、ほかの処理を止めない。"""
        try:
            await adapter.send(channel_id, text, thread_id=thread_id)
        except Exception as e:
            logger.warning("Hub の投稿に失敗しました(%s)", type(e).__name__)

    async def _reply(self, adapter: HubAdapter, msg: InboundMessage, text: str) -> None:
        await self._post(adapter, msg.channel_id, msg.thread_id, text)

    async def _refuse(self, adapter: HubAdapter, msg: InboundMessage, error: Exception) -> None:
        """失敗を返す。権限がないときは、設定に従って黙る(監査には残っている)。"""
        if isinstance(error, HubAccessDeniedError) and not self._reply_denied:
            return
        await self._reply(adapter, msg, describe_error(error))

    async def _announce(
        self, adapter: HubAdapter, msg: InboundMessage, info: SessionInfo, text: str
    ) -> None:
        """セッションのスレッドに知らせる。別の場所で実行した場合は、そこにも返す。"""
        await self._post(adapter, info.thread_id, info.thread_id, text)
        if msg.thread_id != info.thread_id:
            await self._reply(adapter, msg, f"{text} (<#{info.thread_id}>)")

    async def _post_reply(self, adapter: HubAdapter, thread_id: str, message: str) -> None:
        text = safe_external(message[:MAX_REPLY_CHARS])
        if len(message) > MAX_REPLY_CHARS:
            text += "\n…(長いため、以降を省略しました)"
        if len(text) <= adapter.max_message_chars:
            await self._post(adapter, thread_id, thread_id, text)
            return
        try:
            await adapter.send_file(
                thread_id,
                "reply.md",
                text.encode("utf-8", "replace"),
                thread_id=thread_id,
                caption="返事が長いので、添付します。",
            )
        except Exception as e:
            logger.warning("Hub の返事の添付に失敗しました(%s)", type(e).__name__)
            await self._post(
                adapter,
                thread_id,
                thread_id,
                "返事を投稿できませんでした。Orca で確認してください。",
            )

    async def _consume(self) -> None:
        while True:
            update = await self._service.updates.get()
            try:
                await self._deliver(update)
            except Exception as e:
                logger.warning("Hub の変化の投稿に失敗しました(%s)", type(e).__name__)
            finally:
                self._service.updates.task_done()

    async def _deliver(self, update: HubUpdate) -> None:
        info = await self._service.session_for_delivery(update.session_id)
        adapter = self._adapters.get(info.platform)
        if adapter is None:
            return
        # プロンプトの本文は投稿しない(構造化された状態だけを知らせる)
        if update.message is not None:
            await self._post_reply(adapter, info.thread_id, update.message)
        if update.note == "rejected":
            self._noticed[info.id] = update.state
            await self._post(adapter, info.thread_id, info.thread_id, _REJECTED_NOTICE)
            return
        if self._noticed.get(info.id) == update.state:
            return
        self._noticed[info.id] = update.state
        notice = _NOTICES.get(update.state)
        if notice is not None:
            await self._post(adapter, info.thread_id, info.thread_id, notice)

    # ---- コマンド ----

    @staticmethod
    def _caller(msg: InboundMessage) -> HubCaller:
        return HubCaller(
            requester=msg.principal,
            platform=msg.platform,
            channel_id=msg.channel_id,
            thread_id=msg.thread_id,
            is_dm=msg.is_dm,
        )

    def _spawn(self, operation: Coroutine[Any, Any, None]) -> None:
        """承認を待つ操作は裏で行い、コマンドの受付は先に返す。"""
        task = asyncio.create_task(operation)
        self._operations.add(task)
        task.add_done_callback(self._operations.discard)

    async def command(self, adapter: HubAdapter, msg: InboundMessage) -> None:
        action = str(msg.args.get("action") or "")
        try:
            await self._service.check_admin("hub.read", self._caller(msg), adapter)
            if msg.is_dm:
                await self._reply(adapter, msg, "DM では使えません(スレッドが必要です)")
            elif action == "start":
                self._spawn(self._start(adapter, msg))
            elif action == "status":
                await self._reply(adapter, msg, await self._status(msg))
            elif action in ("stop", "resume", "close"):
                info = await self._target(msg)
                if info is None:
                    await self._reply(
                        adapter,
                        msg,
                        "session_id を指定するか、セッションのスレッドで実行してください",
                    )
                elif action == "resume":
                    self._spawn(self._resume(adapter, msg, info))
                else:
                    await self._end(adapter, msg, info, action)
            else:
                await self._reply(adapter, msg, "このコマンドはありません")
        except Exception as e:
            self._log_failure(action, e)
            await self._refuse(adapter, msg, e)

    @staticmethod
    def _log_failure(action: str, error: BaseException) -> None:
        if not isinstance(error, HubError):
            logger.warning("Hub の %s に失敗しました(%s)", action, type(error).__name__)

    async def _target(self, msg: InboundMessage) -> SessionInfo | None:
        session_id = msg.args.get("session_id")
        if session_id:
            return await self._service.get(str(session_id), self._caller(msg))
        if msg.thread_id is None:
            return None
        return await self._service.find_by_thread(msg.thread_id, self._caller(msg))

    async def _start(self, adapter: HubAdapter, msg: InboundMessage) -> None:
        workspace = str(msg.args.get("workspace") or "")
        created: list[str] = []

        async def create_thread() -> str:
            # 名前に指示の本文を入れない
            created.append(await adapter.create_thread(msg.channel_id, f"agent: {workspace}"))
            return created[-1]

        try:
            info = await self._service.start(
                StartSpec(workspace, msg.text),
                self._caller(msg),
                adapter,
                create_thread=create_thread,
            )
        except Exception as e:
            self._log_failure("start", e)
            if not created:
                await self._reply(adapter, msg, describe_error(e))
                return
            # スレッドは消さずに、失敗を残す
            await self._post(
                adapter, created[-1], created[-1], f"開始に失敗しました。{describe_error(e)}"
            )
            await self._reply(adapter, msg, f"開始に失敗しました(<#{created[-1]}>)")
            return
        await self._post(
            adapter,
            info.thread_id,
            info.thread_id,
            f"開始しました(セッション `{info.id}`、作業場所 {info.workspace_key})。\n"
            "このスレッドへの投稿は、外部エージェントへの指示になります。",
        )
        await self._reply(adapter, msg, f"開始しました: <#{info.thread_id}>")

    async def _status(self, msg: InboundMessage) -> str:
        caller = self._caller(msg)
        info = await self._target(msg)
        sessions = [info] if info is not None else await self._service.list_open(caller)
        if not sessions:
            return "開いているセッションはありません"
        lines = []
        for s in sessions:
            notes = []
            if not s.is_open:
                notes.append("閉じています")
            if not s.online:
                notes.append("接続できません")
            if not self._service.workspace_configured(s.workspace_key):
                notes.append("設定から外れています")
            suffix = f"({'、'.join(notes)})" if notes else ""
            lines.append(
                f"`{s.id}` {s.workspace_key} {_STATE_LABELS[s.state]}{suffix} <#{s.thread_id}>"
            )
        return "\n".join(lines)

    async def _resume(self, adapter: HubAdapter, msg: InboundMessage, info: SessionInfo) -> None:
        try:
            resumed = await self._service.resume(info.id, self._caller(msg), adapter)
        except Exception as e:
            self._log_failure("resume", e)
            await self._reply(adapter, msg, describe_error(e))
            return
        self._noticed[resumed.id] = resumed.state
        await self._post(adapter, resumed.thread_id, resumed.thread_id, "再開しました。")
        await self._reply(adapter, msg, f"再開しました: <#{resumed.thread_id}>")

    async def _end(
        self, adapter: HubAdapter, msg: InboundMessage, info: SessionInfo, action: str
    ) -> None:
        caller = self._caller(msg)
        if action == "stop":
            stopped = await self._service.stop(info.id, caller, adapter)
            self._noticed[stopped.id] = stopped.state
            await self._announce(adapter, msg, stopped, "停止しました。")
            return
        if msg.args.get("abandon") is True:
            _, abandoned = await self._service.abandon(info.id, caller, adapter)
        else:
            try:
                await self._service.close(info.id, caller, adapter)
            except (BackendError, SessionOfflineError) as e:
                await self._reply(
                    adapter,
                    msg,
                    f"閉じられませんでした。{describe_error(e)}\n"
                    "外部を止められないまま枠を空けるには、"
                    "`/tg agent close` を abandon を指定して実行してください。",
                )
                return
            abandoned = False
        await self._announce(
            adapter,
            msg,
            info,
            "外部を止めずに閉じました。**外部のエージェントは動き続けているかもしれません。** "
            "Orca の画面で確認してください。"
            if abandoned
            else "閉じました。",
        )

    # ---- スレッドへの投稿 ----

    async def thread_message(self, adapter: HubAdapter, msg: InboundMessage) -> bool:
        """Hub のスレッドへの投稿なら処理して True。True の投稿は、ローカルの LLM に渡さない。"""
        if msg.thread_id is None or not await self._service.is_hub_thread(
            msg.platform, msg.thread_id
        ):
            return False
        try:
            await self._instruct(adapter, msg, msg.thread_id)
        except Exception as e:
            self._log_failure("send", e)
            await self._refuse(adapter, msg, e)
        return True

    async def _instruct(self, adapter: HubAdapter, msg: InboundMessage, thread_id: str) -> None:
        caller = self._caller(msg)
        await self._service.check_admin("hub.send", caller, adapter)
        info = await self._service.thread_session(msg.platform, thread_id)
        if info is None:
            await self._reply(
                adapter,
                msg,
                "このスレッドのセッションは開始できませんでした。"
                "`/tg agent start` でやり直してください。",
            )
            return
        if not info.is_open:
            await self._reply(
                adapter,
                msg,
                "このセッションは閉じています。指示は送っていません。"
                "`/tg agent start` で新しく始めてください。",
            )
            return
        if msg.attachments:
            await self._reply(
                adapter, msg, "添付ファイルはまだ渡せないため、この投稿は送っていません。"
            )
            return

        def notify() -> Awaitable[object]:
            # メッセージにはリアクション。スラッシュコマンドは付ける先がないので、短く投稿する
            if msg.command is None:
                return adapter.react(
                    msg.channel_id, msg.message_id, ACCEPTED_EMOJI, thread_id=thread_id
                )
            return adapter.send(msg.channel_id, "受け付けました", thread_id=thread_id)

        await self._service.send(info.id, msg.text, caller, adapter, notify=notify)
        self._noticed[info.id] = "running"
