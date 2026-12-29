"""Dispatcher: 受信を、認可 → コマンド解釈 → キュー投入の順に処理する(docs/DESIGN.md 2.4 節)。"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace

from tsumugi.adapters.base import Adapter, HubAdapter
from tsumugi.core.attachments import AttachmentError, AttachmentProcessor, is_image
from tsumugi.core.auth import Authorizer
from tsumugi.core.bodylog import BodyLog
from tsumugi.core.commands import Commands
from tsumugi.core.hub_entry import HubEntry
from tsumugi.core.llm.presets import PresetRegistry
from tsumugi.core.queue import Job, QueueClosedError, QueueFullError, TaskQueue
from tsumugi.core.store.repos import SettingsRepo
from tsumugi.core.types import InboundMessage, MessageRef

logger = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 32_000
_PRESET_OPTION_RE = re.compile(r"^\s*--preset[ =]+(\S+)\s*", re.ASCII)
_NOTICE_KEY = "bodylog_notified"


class Dispatcher:
    """`InboundHandler` の実装。"""

    def __init__(
        self,
        *,
        adapters: Mapping[str, Adapter],
        auth: Authorizer,
        bodylog: BodyLog,
        queue: TaskQueue,
        commands: Commands,
        presets: PresetRegistry,
        attachments: AttachmentProcessor,
        settings: SettingsRepo,
        deny_response: str,
        notify_members: bool,
        retain_days: int,
    ) -> None:
        self._adapters = adapters
        self._auth = auth
        self._bodylog = bodylog
        self._queue = queue
        self._commands = commands
        self._presets = presets
        self._attachments = attachments
        self._settings = settings
        self._deny_response = deny_response
        self._notify_members = notify_members
        self._retain_days = retain_days
        self._hub: HubEntry | None = None
        self._hub_adapters: Mapping[str, HubAdapter] = {}
        self._disabled_hub_thread: Callable[[str, str], Awaitable[bool]] | None = None

    def block_disabled_hub_threads(
        self, is_hub_thread: Callable[[str, str], Awaitable[bool]]
    ) -> None:
        """Hub を組み込まないときも、以前の Hub のスレッドの投稿は LLM に渡さない。"""
        self._disabled_hub_thread = is_hub_thread

    def attach_hub(self, hub: HubEntry, adapters: Mapping[str, HubAdapter]) -> None:
        """Agent Hub を組み込む。呼ばなければ、受信の扱いは変わらない。"""
        self._hub = hub
        self._hub_adapters = adapters

    async def __call__(self, msg: InboundMessage) -> None:
        adapter = self._adapters.get(msg.platform)
        if adapter is None:
            logger.warning("Adapter のない基盤からの受信を無視しました")
            return
        try:
            await self._handle(adapter, msg)
        except Exception:
            logger.exception("受信の処理に失敗しました")
            try:
                await self._reply(adapter, msg, "処理に失敗しました")
            except Exception:
                logger.exception("失敗の応答を送れませんでした")

    async def _reply(self, adapter: Adapter, msg: InboundMessage, text: str) -> MessageRef:
        return await adapter.send(msg.channel_id, text, thread_id=msg.thread_id)

    async def _handle(self, adapter: Adapter, msg: InboundMessage) -> None:
        command = msg.command or "ai"
        hub_adapter = self._hub_adapters.get(msg.platform)
        hub = self._hub if hub_adapter is not None else None
        # agent はコマンドの権限表にないので、基盤とユーザーの確認の後、admin の確認は Hub が行う
        if (
            hub is not None
            and hub_adapter is not None
            and command == "agent"
            and self._auth.check_access(msg).allowed
        ):
            await hub.command(hub_adapter, msg)
            return
        if not (await self._auth.authorize(msg)).allowed:
            if self._deny_response == "reply":
                await self._reply(adapter, msg, "この操作は利用できません")
            return
        if command == "ai":
            # Hub のスレッドへの投稿は、ローカルの LLM に渡さない
            if (
                hub is not None
                and hub_adapter is not None
                and await hub.thread_message(hub_adapter, msg)
            ):
                return
            if (
                self._disabled_hub_thread is not None
                and msg.thread_id is not None
                and await self._disabled_hub_thread(msg.platform, msg.thread_id)
            ):
                await self._reply(
                    adapter,
                    msg,
                    "このスレッドは Agent Hub のものですが、Hub は無効です。投稿は送っていません。",
                )
                return
            await self._submit(adapter, msg)
        else:
            await self._commands.run(adapter, command, msg)

    async def _notify_recording(self, adapter: Adapter, msg: InboundMessage) -> None:
        """記録していることを、初回の利用時に知らせる(4.4 節)。"""
        scope = f"user:{msg.principal}"
        if not self._notify_members or await self._settings.get(scope, _NOTICE_KEY):
            return
        await self._reply(
            adapter,
            msg,
            f"このインスタンスは、指示と回答を {self._retain_days} 日間記録し、"
            "admin が閲覧できます。",
        )
        await self._settings.set(scope, _NOTICE_KEY, "1", by=msg.principal)

    async def _submit(self, adapter: Adapter, msg: InboundMessage) -> None:
        text = msg.text
        preset_name = msg.args.get("preset")
        if preset_name is None and (option := _PRESET_OPTION_RE.match(text)):
            preset_name, text = option.group(1), text[option.end() :]
        if preset_name is None:
            preset_name = await self._commands.default_preset()
        if preset_name not in self._presets.names():
            await self._reply(adapter, msg, "そのプリセットはありません")
            return
        preset = self._presets.get(preset_name)
        if not text.strip() and not msg.attachments:
            await self._reply(adapter, msg, "指示を入力してください")
            return
        if len(text) > MAX_PROMPT_CHARS:
            await self._reply(adapter, msg, f"指示は {MAX_PROMPT_CHARS} 文字までです")
            return
        try:
            self._attachments.precheck(msg.attachments)
        except AttachmentError as e:
            await self._reply(adapter, msg, f"添付を受け付けられません: {e}")
            return
        if not preset.vision and any(is_image(a.filename) for a in msg.attachments):
            await self._reply(
                adapter,
                msg,
                f"プリセット {preset.name} は画像を扱えません(preset を選んでください)",
            )
            return
        await self._notify_recording(adapter, msg)

        async def acknowledge(job: Job) -> MessageRef:
            await self._bodylog.write(job.id, "prompt", job.msg.text, principal=msg.principal)
            ahead = self._queue.waiting_ahead()
            state = "考え中..." if ahead is None else f"待機中...(前に {ahead} 件)"
            return await self._reply(adapter, msg, f"{state}(タスク {job.id})")

        try:
            await self._queue.submit(replace(msg, text=text), preset.name, ack=acknowledge)
        except QueueFullError as e:
            await self._reply(adapter, msg, str(e))
        except QueueClosedError:
            await self._reply(adapter, msg, "停止中のため、受け付けられません")
