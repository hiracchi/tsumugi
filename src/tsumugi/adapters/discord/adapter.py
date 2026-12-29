"""Discord の接続と入出力。"""

from __future__ import annotations

import asyncio
import io
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Any

import discord
from discord import app_commands

from tsumugi.adapters.base import AdapterStartError, InboundHandler
from tsumugi.adapters.discord import views
from tsumugi.adapters.discord.formatting import (
    discord_length,
    mention,
    prepare_mentions,
    safe_filename,
)
from tsumugi.config.models import DiscordAdapterConfig
from tsumugi.core.types import (
    ApprovalRequest,
    ApprovalResult,
    Attachment,
    InboundMessage,
    MessageRef,
    PrincipalId,
)

logger = logging.getLogger(__name__)
_START_TIMEOUT = 60.0
_STOP_TIMEOUT = 5.0
_CANCEL_TIMEOUT = 2.0
_EMPTY = "(本文はありません)"
_LONG = "本文が長いため、全文を添付します。"
_USER_ID = re.compile(r"discord:([0-9]{1,20})\Z", re.ASCII)


def _prepare_text(text: str) -> tuple[str, discord.AllowedMentions, discord.File | None]:
    content, allowed = prepare_mentions(text)
    if discord_length(content) > 2000:
        upload = discord.File(
            io.BytesIO(content.encode("utf-8", "replace")), filename="message.txt"
        )
        return _LONG, discord.AllowedMentions.none(), upload
    return content or _EMPTY, allowed, None


class _SyncError(Exception):
    pass


def _attachment(item: discord.Attachment) -> Attachment:
    async def fetch() -> bytes:
        data = await item.read()
        if len(data) > item.size:
            raise ValueError("添付のサイズが申告値を超えています")
        return data

    return Attachment(item.filename, item.size, item.content_type, fetch)


def _location(channel: discord.abc.Snowflake) -> tuple[str, str | None]:
    if isinstance(channel, discord.Thread):
        return str(channel.parent_id), str(channel.id)
    return str(channel.id), None


class DiscordAdapter:
    platform = "discord"
    max_message_chars = 2000

    def __init__(
        self,
        config: DiscordAdapterConfig,
        token: str,
        command_name: str,
        *,
        client: discord.Client | None = None,
        on_fatal: Callable[[], None] | None = None,
    ) -> None:
        self._config = config
        self._token = token
        self.on_fatal = on_fatal
        if client is None:
            intents = discord.Intents.none()
            intents.guilds = True
            intents.guild_messages = True
            intents.dm_messages = True
            intents.message_content = True
            client = discord.Client(
                intents=intents, allowed_mentions=discord.AllowedMentions.none()
            )
        self._client = client
        self._handler: InboundHandler | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._connection: asyncio.Task[None] | None = None
        self._stopping = False
        self._started = False
        client.event(self.on_message)
        client.event(self.on_interaction)
        self.tree = app_commands.CommandTree(client, fallback_to_global=False)
        self.tree.error(self._tree_error)
        self._guild_group = guild_group = self._commands(command_name, dm=False)
        self._agent_commands = False
        for guild_id in config.allowed_guilds:
            self.tree.add_command(guild_group, guild=discord.Object(id=int(guild_id)))
        if config.allow_dm:
            self.tree.add_command(self._commands(command_name, dm=True))

    def _commands(self, name: str, *, dm: bool) -> app_commands.Group:
        contexts = app_commands.AppCommandContext(
            guild=False, dm_channel=True, private_channel=False
        )
        group = app_commands.Group(
            name=name, description="tsumugi の操作", allowed_contexts=contexts if dm else None
        )

        @group.command(name="ai", description="指示を投入する")
        async def ai(
            interaction: discord.Interaction[discord.Client],
            prompt: str,
            preset: str | None = None,
            file: discord.Attachment | None = None,
        ) -> None:
            args = {} if preset is None else {"preset": preset}
            await self._command(interaction, "ai", args, prompt, [] if file is None else [file])

        @group.command(name="queue", description="タスクを表示する")
        async def queue(interaction: discord.Interaction[discord.Client]) -> None:
            await self._command(interaction, "queue", {})

        @group.command(name="cancel", description="タスクを取り消す")
        async def cancel(interaction: discord.Interaction[discord.Client], task_id: str) -> None:
            await self._command(interaction, "cancel", {"task_id": task_id})

        @group.command(name="defer", description="タスクを後回しにする")
        async def defer(interaction: discord.Interaction[discord.Client], task_id: str) -> None:
            await self._command(interaction, "defer", {"task_id": task_id})

        @group.command(name="kill", description="実行中のタスクを停止する")
        async def kill(interaction: discord.Interaction[discord.Client]) -> None:
            await self._command(interaction, "kill", {})

        @group.command(name="model", description="プリセットを確認または変更する")
        async def model(
            interaction: discord.Interaction[discord.Client], preset: str | None = None
        ) -> None:
            await self._command(interaction, "model", {} if preset is None else {"preset": preset})

        history = app_commands.Group(name="history", description="会話履歴", parent=group)

        @history.command(name="clear", description="自分の履歴を削除する")
        async def clear(interaction: discord.Interaction[discord.Client]) -> None:
            await self._command(interaction, "history", {"action": "clear"})

        @group.command(name="bodylog", description="本文ログを取得する")
        async def bodylog(interaction: discord.Interaction[discord.Client], task_id: str) -> None:
            await self._command(interaction, "bodylog", {"task_id": task_id})

        @group.command(name="audit", description="監査ログを取得する")
        async def audit(interaction: discord.Interaction[discord.Client]) -> None:
            await self._command(interaction, "audit", {})

        @group.command(name="restart", description="再起動する")
        async def restart(interaction: discord.Interaction[discord.Client]) -> None:
            await self._command(interaction, "restart", {})

        return group

    def enable_agent_commands(self, workspaces: Sequence[str]) -> None:
        """`/tg agent` をサーバーのコマンドに足す。DM にはスレッドがないので、足さない。"""
        if self._agent_commands:
            return
        self._agent_commands = True
        group = app_commands.Group(
            name="agent", description="外部エージェントの操作(admin)", parent=self._guild_group
        )
        # 選択肢は Discord の上限が 25 件。超える場合はキーを入力する(設定にないキーは拒否する)
        choices = (
            [app_commands.Choice(name=w, value=w) for w in workspaces]
            if len(workspaces) <= 25
            else []
        )

        @group.command(name="start", description="セッションを開始する(承認が必要)")
        @app_commands.describe(workspace="作業場所", instruction="最初の指示")
        async def start(
            interaction: discord.Interaction[discord.Client], workspace: str, instruction: str
        ) -> None:
            args = {"action": "start", "workspace": workspace}
            await self._command(interaction, "agent", args, instruction)

        if choices:
            app_commands.choices(workspace=choices)(start)

        async def run(
            interaction: discord.Interaction[discord.Client],
            action: str,
            session_id: str | None,
            **extra: Any,
        ) -> None:
            args: dict[str, Any] = {"action": action, **extra}
            if session_id is not None:
                args["session_id"] = session_id
            await self._command(interaction, "agent", args)

        @group.command(name="status", description="開いているセッションを表示する")
        async def status(
            interaction: discord.Interaction[discord.Client], session_id: str | None = None
        ) -> None:
            await run(interaction, "status", session_id)

        @group.command(name="stop", description="セッションの外部の作業を停止する")
        async def stop(
            interaction: discord.Interaction[discord.Client], session_id: str | None = None
        ) -> None:
            await run(interaction, "stop", session_id)

        @group.command(name="resume", description="停止したセッションを再開する(承認が必要)")
        async def resume(
            interaction: discord.Interaction[discord.Client], session_id: str | None = None
        ) -> None:
            await run(interaction, "resume", session_id)

        @group.command(name="close", description="セッションを閉じて枠を空ける")
        @app_commands.describe(abandon="止められないときは、外部を止めずに閉じる")
        async def close(
            interaction: discord.Interaction[discord.Client],
            session_id: str | None = None,
            abandon: bool = False,
        ) -> None:
            await run(interaction, "close", session_id, abandon=abandon)

    async def create_thread(self, channel_id: str, name: str) -> str:
        channel = await self._channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            raise ValueError("このチャンネルにはスレッドを作れません")
        thread = await channel.create_thread(
            name=name[:100], type=discord.ChannelType.public_thread, auto_archive_duration=1440
        )
        return str(thread.id)

    async def react(
        self, channel_id: str, message_id: str, emoji: str, *, thread_id: str | None = None
    ) -> None:
        destination = await self._channel(thread_id or channel_id)
        get_partial = getattr(destination, "get_partial_message", None)
        if not callable(get_partial):
            raise ValueError("リアクションを付けられないチャンネルです")
        await get_partial(int(message_id)).add_reaction(emoji)

    async def _tree_error(
        self, interaction: discord.Interaction[discord.Client], error: app_commands.AppCommandError
    ) -> None:
        logger.warning("スラッシュコマンドの処理に失敗しました")
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "コマンドを処理できませんでした",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except discord.HTTPException, discord.InteractionResponded:
            pass

    async def _sync(self) -> None:
        successes = 0
        for index, guild_id in enumerate(self._config.allowed_guilds, 1):
            try:
                await self.tree.sync(guild=discord.Object(id=int(guild_id)))
                successes += 1
            except Exception as error:
                logger.warning(
                    "サーバー %d 番目のコマンド同期に失敗しました: %s",
                    index,
                    type(error).__name__,
                )
        try:
            await self.tree.sync()
            if self._config.allow_dm or not self._config.allowed_guilds:
                successes += 1
        except Exception as error:
            logger.warning("グローバルコマンドの同期に失敗しました: %s", type(error).__name__)
        if not successes:
            raise _SyncError("Discord のコマンドを同期できませんでした")

    async def start(self, handler: InboundHandler) -> None:
        self._stopping = False
        self._handler = handler
        ready: asyncio.Task[None] | None = None
        try:
            async with asyncio.timeout(_START_TIMEOUT):
                await self._client.login(self._token)
                self._connection = asyncio.create_task(self._client.connect())
                ready = asyncio.create_task(self._client.wait_until_ready())
                done, _ = await asyncio.wait(
                    (ready, self._connection), return_when=asyncio.FIRST_COMPLETED
                )
                if self._connection in done:
                    self._connection.result()
                    raise RuntimeError("Discord の接続が準備前に終了しました")
                await ready
                sync = asyncio.create_task(self._sync())
                try:
                    done, _ = await asyncio.wait(
                        (sync, self._connection), return_when=asyncio.FIRST_COMPLETED
                    )
                    if self._connection in done:
                        self._connection.result()
                        raise RuntimeError("Discord の接続が準備前に終了しました")
                    try:
                        await sync
                    except Exception:
                        raise _SyncError from None
                finally:
                    if not sync.done():
                        sync.cancel()
                        await asyncio.gather(sync, return_exceptions=True)
                self._started = True
                self._connection.add_done_callback(self._connection_done)
                logger.info("Discord に接続しました")
        except asyncio.CancelledError:
            try:
                await self.stop()
            except Exception:
                logger.warning("Discord の後始末に失敗しました")
            raise
        except Exception as error:
            logger.warning("Discord の起動に失敗しました: %s", type(error).__name__)
            try:
                await self.stop()
            except Exception:
                logger.warning("Discord の後始末に失敗しました")
            if isinstance(error, discord.LoginFailure):
                reason = "Discord のトークンが無効です"
            elif isinstance(error, discord.PrivilegedIntentsRequired):
                reason = "Discord の Message Content Intent を確認してください"
            elif isinstance(error, TimeoutError):
                reason = "Discord の起動が時間切れになりました"
            elif isinstance(error, _SyncError):
                reason = "Discord のコマンドを同期できませんでした"
            else:
                reason = "Discord の起動に失敗しました"
            raise AdapterStartError(reason) from None
        finally:
            if ready is not None and not ready.done():
                ready.cancel()
                await asyncio.gather(ready, return_exceptions=True)

    def _connection_done(self, task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()
        if self._started and not self._stopping:
            self._started = False
            logger.error("Discord の接続が終了しました")
            if self.on_fatal is not None:
                self.on_fatal()

    async def stop(self) -> None:
        self._stopping = True
        self._handler = None
        self._started = False
        pending = set(self._tasks)
        current = asyncio.current_task()
        if current is not None:
            pending.discard(current)
        if pending:
            _, pending = await asyncio.wait(pending, timeout=_STOP_TIMEOUT)
            for task in pending:
                task.cancel()
            if pending:
                _, pending = await asyncio.wait(pending, timeout=_CANCEL_TIMEOUT)
                if pending:
                    logger.warning("受信処理の終了を確認できませんでした")
        try:
            await self._client.close()
        finally:
            if self._connection is not None:
                if not self._connection.done():
                    self._connection.cancel()
                await asyncio.gather(self._connection, return_exceptions=True)
                self._connection = None

    async def _dispatch(self, message: InboundMessage) -> None:
        handler = self._handler
        if handler is None or self._stopping:
            return
        task = asyncio.current_task()
        owned = task is not None and task not in self._tasks
        if task is not None and owned:
            self._tasks.add(task)
        try:
            await handler(message)
        except Exception:
            logger.warning("受信の処理に失敗しました")
        finally:
            if task is not None and owned:
                self._tasks.discard(task)

    async def _command(
        self,
        interaction: discord.Interaction[discord.Client],
        command: str,
        args: dict[str, Any],
        text: str = "",
        files: list[discord.Attachment] | None = None,
    ) -> None:
        task = asyncio.current_task()
        owned = task is not None and task not in self._tasks
        if task is not None and owned:
            self._tasks.add(task)
        try:
            if self._stopping:
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            try:
                channel = interaction.channel
                if channel is None or isinstance(channel, discord.GroupChannel):
                    return
                if interaction.guild_id is None and not isinstance(channel, discord.DMChannel):
                    return
                channel_id, thread_id = _location(channel)
                await self._dispatch(
                    InboundMessage(
                        self.platform,
                        f"discord:{interaction.user.id}",
                        channel_id,
                        thread_id,
                        str(interaction.id),
                        text,
                        attachments=[_attachment(f) for f in files or []],
                        command=command,
                        args=args,
                        guild_id=(
                            str(interaction.guild_id) if interaction.guild_id is not None else None
                        ),
                        is_dm=interaction.guild_id is None,
                    )
                )
            finally:
                try:
                    await interaction.delete_original_response()
                except discord.HTTPException:
                    logger.warning("コマンドの一時応答を削除できませんでした")
        finally:
            if task is not None and owned:
                self._tasks.discard(task)

    async def on_message(self, message: discord.Message) -> None:
        user = self._client.user
        if (
            user is None
            or message.author.bot
            or message.author.id == user.id
            or message.webhook_id is not None
            or message.type not in (discord.MessageType.default, discord.MessageType.reply)
            or isinstance(message.channel, discord.GroupChannel)
        ):
            return
        text = message.content
        pattern = rf"<@!?{user.id}>"
        mentioned = re.search(pattern, text) is not None
        channel_id, thread_id = _location(message.channel)
        is_dm = isinstance(message.channel, discord.DMChannel)
        if message.guild is None and not is_dm:
            return
        if not is_dm and not mentioned and channel_id not in self._config.allowed_channels:
            return
        text = re.sub(pattern, "", text)
        await self._dispatch(
            InboundMessage(
                self.platform,
                f"discord:{message.author.id}",
                channel_id,
                thread_id,
                str(message.id),
                text,
                attachments=[_attachment(a) for a in message.attachments],
                guild_id=str(message.guild.id) if message.guild is not None else None,
                is_dm=is_dm,
            )
        )

    async def on_interaction(self, interaction: discord.Interaction[discord.Client]) -> None:
        if interaction.type is not discord.InteractionType.component:
            return
        data: Mapping[str, object] = interaction.data or {}
        custom_id = data.get("custom_id")
        if (
            not isinstance(custom_id, str)
            or not views.is_approval_custom_id(custom_id)
            or views.is_active_approval(custom_id)
            or views.was_handled(interaction.id)
        ):
            return
        with suppress(discord.InteractionResponded, discord.HTTPException):
            await interaction.response.send_message(
                "この承認は無効です",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def _channel(self, channel_id: str) -> discord.abc.Messageable:
        ident = int(channel_id)
        channel = self._client.get_channel(ident)
        if channel is None:
            channel = await self._client.fetch_channel(ident)
        if not isinstance(channel, discord.abc.Messageable):
            raise ValueError("送信できないチャンネルです")
        return channel

    async def send(self, channel_id: str, text: str, *, thread_id: str | None = None) -> MessageRef:
        destination = await self._channel(thread_id or channel_id)
        content, allowed, upload = _prepare_text(text)
        try:
            if upload is None:
                message = await destination.send(
                    content, allowed_mentions=allowed, suppress_embeds=True
                )
            else:
                message = await destination.send(
                    content, file=upload, allowed_mentions=allowed, suppress_embeds=True
                )
        finally:
            if upload is not None:
                upload.close()
        return MessageRef(self.platform, channel_id, str(message.id), thread_id)

    async def edit(self, ref: MessageRef, text: str) -> None:
        destination = await self._channel(ref.thread_id or ref.channel_id)
        get_partial = getattr(destination, "get_partial_message", None)
        if not callable(get_partial):
            raise ValueError("メッセージを編集できないチャンネルです")
        partial = get_partial(int(ref.message_id))
        content, allowed, upload = _prepare_text(text)
        try:
            # 編集では flags を送らないため、送信時の埋め込み抑止が残る。
            if upload is None:
                await partial.edit(content=content, allowed_mentions=allowed)
            else:
                await partial.edit(
                    content=content,
                    attachments=[upload],
                    allowed_mentions=allowed,
                )
        finally:
            if upload is not None:
                upload.close()

    async def send_file(
        self,
        channel_id: str,
        filename: str,
        data: bytes,
        *,
        thread_id: str | None = None,
        caption: str | None = None,
    ) -> MessageRef:
        destination = await self._channel(thread_id or channel_id)
        content, allowed = prepare_mentions(caption or "")
        upload = discord.File(io.BytesIO(data), filename=safe_filename(filename))
        caption_file = None
        try:
            if discord_length(content) > self.max_message_chars:
                caption_name = "caption.txt" if upload.filename != "caption.txt" else "_caption.txt"
                caption_file = discord.File(
                    io.BytesIO(content.encode("utf-8", "replace")), filename=caption_name
                )
                message = await destination.send(
                    _LONG,
                    files=[upload, caption_file],
                    allowed_mentions=discord.AllowedMentions.none(),
                    suppress_embeds=True,
                )
            else:
                message = await destination.send(
                    content or None, file=upload, allowed_mentions=allowed, suppress_embeds=True
                )
        finally:
            upload.close()
            if caption_file is not None:
                caption_file.close()
        return MessageRef(self.platform, channel_id, str(message.id), thread_id)

    async def _user(self, principal: PrincipalId) -> discord.User:
        match = _USER_ID.fullmatch(principal)
        if match is None or not 0 < int(match[1]) < 2**64:
            raise ValueError("Discord の主体 ID が不正です")
        return self._client.get_user(int(match[1])) or await self._client.fetch_user(int(match[1]))

    async def send_dm(self, principal: PrincipalId, text: str) -> bool:
        try:
            user = await self._user(principal)
            content, allowed, upload = _prepare_text(text)
            try:
                if upload is None:
                    await user.send(content, allowed_mentions=allowed, suppress_embeds=True)
                else:
                    await user.send(
                        content, file=upload, allowed_mentions=allowed, suppress_embeds=True
                    )
            finally:
                if upload is not None:
                    upload.close()
            return True
        except Exception:
            logger.warning("DM の送信に失敗しました")
            return False

    async def send_dm_file(self, principal: PrincipalId, filename: str, data: bytes) -> bool:
        try:
            user = await self._user(principal)
            upload = discord.File(io.BytesIO(data), filename=safe_filename(filename))
            try:
                await user.send(
                    file=upload,
                    allowed_mentions=discord.AllowedMentions.none(),
                    suppress_embeds=True,
                )
            finally:
                upload.close()
            return True
        except Exception:
            logger.warning("DM のファイル送信に失敗しました")
            return False

    def mention(self, principal: PrincipalId) -> str:
        return mention(principal)

    async def request_approval(
        self,
        channel_id: str,
        request: ApprovalRequest,
        *,
        eligible: frozenset[PrincipalId],
        thread_id: str | None = None,
    ) -> ApprovalResult:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + request.timeout_sec
        try:
            try:
                async with asyncio.timeout_at(deadline):
                    destination = await self._channel(thread_id or channel_id)
            except TimeoutError:
                return ApprovalResult("timeout")
            guild = getattr(destination, "guild", None)
            limit = (
                guild.filesize_limit
                if guild is not None
                else discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES
            )
            remaining = deadline - loop.time()
            if remaining <= 0:
                return ApprovalResult("timeout")
            return await views.request_approval(
                destination,
                replace(request, timeout_sec=remaining),
                eligible=eligible,
                file_size_limit=limit,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("承認先を取得できなかったため拒否しました")
            return ApprovalResult("denied")
