from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import discord
import pytest
from tests.adapters.test_discord_views import FakeDestination, FakeInteraction, request

from tsumugi.adapters.base import AdapterStartError
from tsumugi.adapters.discord import adapter as module
from tsumugi.adapters.discord import views
from tsumugi.adapters.discord.adapter import DiscordAdapter
from tsumugi.config.models import DiscordAdapterConfig
from tsumugi.core.types import ApprovalResult, InboundMessage, MessageRef


def make_adapter(*, dm: bool = True, guilds: list[str] | None = None) -> DiscordAdapter:
    config = DiscordAdapterConfig(
        type="discord",
        token_env="TOKEN",
        allowed_guilds=guilds if guilds is not None else ["1"],
        allowed_channels=["2"],
        allow_dm=dm,
    )
    return DiscordAdapter(config, "dummy", "tg")


class Sent:
    def __init__(self, content: str | None, kwargs: dict[str, Any]) -> None:
        self.id = 8
        self.content = content
        self.kwargs = kwargs
        file = kwargs.get("file")
        self.file = (file.filename, file.fp.read()) if file is not None else None
        self.files = [(item.filename, item.fp.read()) for item in kwargs.get("files", [])]
        self.edits: list[dict[str, Any]] = []
        self.attachments: list[Any] = []

    async def edit(self, **kwargs: Any) -> None:
        attachment = kwargs.get("attachments")
        if attachment:
            kwargs["captured"] = (attachment[0].filename, attachment[0].fp.read())
        self.edits.append(kwargs)


class Destination:
    def __init__(self, *, guild: Any = None) -> None:
        self.guild = guild
        self.messages: list[Sent] = []

    async def send(self, content: str | None = None, **kwargs: Any) -> Sent:
        message = Sent(content, kwargs)
        self.messages.append(message)
        return message

    def get_partial_message(self, message_id: int) -> Sent:
        assert message_id == 8
        return self.messages[-1]


class Response:
    def __init__(self) -> None:
        self.deferred: dict[str, Any] | None = None
        self.messages: list[tuple[str, dict[str, Any]]] = []

    async def defer(self, **kwargs: Any) -> None:
        self.deferred = kwargs

    async def send_message(self, text: str, **kwargs: Any) -> None:
        self.messages.append((text, kwargs))

    def is_done(self) -> bool:
        return self.deferred is not None or bool(self.messages)


def interaction(*, guild: int | None = 1, channel: Any = None) -> Any:
    return SimpleNamespace(
        id=9,
        user=discord.Object(id=3),
        guild_id=guild,
        channel=channel or discord.Object(id=2),
        response=Response(),
        delete_original_response=AsyncMock(),
        type=discord.InteractionType.component,
        data={},
    )


def dm_channel() -> discord.DMChannel:
    channel = discord.DMChannel.__new__(discord.DMChannel)
    channel.id = 2
    return channel


async def test_command_tree_registration_and_arguments() -> None:
    adapter = make_adapter()
    guild_group = adapter.tree.get_command("tg", guild=discord.Object(id=1))
    global_group = adapter.tree.get_command("tg")
    assert isinstance(guild_group, discord.app_commands.Group)
    assert isinstance(global_group, discord.app_commands.Group)
    assert guild_group is not global_group
    assert guild_group.allowed_contexts is None
    assert global_group.allowed_contexts is not None
    assert global_group.allowed_contexts.dm_channel
    assert not global_group.allowed_contexts.guild
    assert guild_group.to_dict(adapter.tree)["name"] == "tg"
    assert global_group.to_dict(adapter.tree)["contexts"] == [1]
    received: list[InboundMessage] = []

    async def handler(msg: InboundMessage) -> None:
        received.append(msg)

    adapter._handler = handler
    expected: dict[str, tuple[str, dict[str, str], str, dict[str, str]]] = {
        "ai": ("ai", {"preset": "fast"}, "hello", {"prompt": "hello", "preset": "fast"}),
        "queue": ("queue", {}, "", {}),
        "cancel": ("cancel", {"task_id": "t"}, "", {"task_id": "t"}),
        "defer": ("defer", {"task_id": "t"}, "", {"task_id": "t"}),
        "kill": ("kill", {}, "", {}),
        "model": ("model", {}, "", {}),
        "bodylog": ("bodylog", {"task_id": "t"}, "", {"task_id": "t"}),
        "audit": ("audit", {}, "", {}),
        "restart": ("restart", {}, "", {}),
    }
    for name, (command, args, text, options) in expected.items():
        registered = guild_group.get_command(name)
        assert isinstance(registered, discord.app_commands.Command)
        event = interaction()
        callback = cast(Callable[..., Awaitable[None]], registered.callback)
        await callback(event, **options)
        result = received[-1]
        assert (result.command, result.args, result.text) == (command, args, text)
        assert (result.principal, result.guild_id, result.channel_id) == ("discord:3", "1", "2")
        assert event.response.deferred == {"ephemeral": True, "thinking": True}
        event.delete_original_response.assert_awaited_once()
    history = guild_group.get_command("history")
    assert isinstance(history, discord.app_commands.Group)
    clear = history.get_command("clear")
    assert isinstance(clear, discord.app_commands.Command)
    await cast(Callable[..., Awaitable[None]], clear.callback)(
        interaction(guild=None, channel=dm_channel())
    )
    assert received[-1].args == {"action": "clear"}
    assert received[-1].is_dm
    assert received[-1].guild_id is None
    model = guild_group.get_command("model")
    assert isinstance(model, discord.app_commands.Command)
    await cast(Callable[..., Awaitable[None]], model.callback)(interaction(), preset="fast")
    assert received[-1].args == {"preset": "fast"}
    ai = guild_group.get_command("ai")
    assert isinstance(ai, discord.app_commands.Command)
    await cast(Callable[..., Awaitable[None]], ai.callback)(interaction(), prompt="hello")
    assert received[-1].args == {}
    assert make_adapter(dm=False).tree.get_command("tg") is None


@pytest.mark.parametrize("dm", [False, True])
async def test_sync_serializes_guild_and_global_commands(
    dm: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = make_adapter(dm=dm)
    adapter._client._connection.application_id = 42
    guild_sync = AsyncMock(return_value=[])
    global_sync = AsyncMock(return_value=[])
    monkeypatch.setattr(adapter.tree._http, "bulk_upsert_guild_commands", guild_sync)
    monkeypatch.setattr(adapter.tree._http, "bulk_upsert_global_commands", global_sync)
    await adapter._sync()
    guild_sync.assert_awaited_once()
    global_sync.assert_awaited_once()
    assert guild_sync.await_args is not None
    assert global_sync.await_args is not None
    guild_args, guild_kwargs = guild_sync.await_args
    global_args, global_kwargs = global_sync.await_args
    assert guild_args == (42, 1)
    assert guild_kwargs["payload"][0]["name"] == "tg"
    assert global_args == (42,)
    global_payload = global_kwargs["payload"]
    if dm:
        assert len(global_payload) == 1
        assert global_payload[0]["contexts"] == [1]
    else:
        assert global_payload == []
    assert "同期に失敗" not in caplog.text


async def test_attachment_is_lazy_and_checked() -> None:
    item = SimpleNamespace(filename="a.txt", size=2, content_type="text/plain", read=AsyncMock())
    item.read.return_value = b"abc"
    attachment = module._attachment(cast(discord.Attachment, item))
    item.read.assert_not_awaited()
    with pytest.raises(ValueError, match="サイズ"):
        await attachment.fetch()
    item.read.return_value = b"ab"
    assert await attachment.fetch() == b"ab"


async def test_intents_are_minimal() -> None:
    adapter = make_adapter()
    intents = adapter._client.intents
    assert intents.guilds
    assert intents.guild_messages
    assert intents.dm_messages
    assert intents.message_content
    assert not intents.members
    assert not intents.presences
    mentions = adapter._client.allowed_mentions
    assert mentions is not None
    allowed: Any = mentions.to_dict()
    assert allowed == {"parse": []}


async def test_slash_attachment() -> None:
    adapter = make_adapter()
    received: list[InboundMessage] = []

    async def handler(msg: InboundMessage) -> None:
        received.append(msg)

    adapter._handler = handler
    item = SimpleNamespace(
        filename="a", size=1, content_type=None, read=AsyncMock(return_value=b"x")
    )
    await adapter._command(interaction(), "ai", {}, "hello", [cast(discord.Attachment, item)])
    assert await received[0].attachments[0].fetch() == b"x"


async def test_command_without_channel_and_delete_failure(caplog: pytest.LogCaptureFixture) -> None:
    adapter = make_adapter()
    event = interaction()
    event.channel = None
    response: Any = SimpleNamespace(status=400, reason="bad")
    event.delete_original_response = AsyncMock(
        side_effect=discord.HTTPException(response, "secret")
    )
    await adapter._command(event, "queue", {})
    assert "一時応答" in caplog.text
    assert "secret" not in caplog.text


async def test_messages_filter_and_normalize(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(type(adapter._client), "user", property(lambda _: discord.Object(id=4)))
    received: list[InboundMessage] = []

    async def handler(msg: InboundMessage) -> None:
        received.append(msg)

    adapter._handler = handler
    message = SimpleNamespace(
        id=5,
        author=SimpleNamespace(id=3, bot=False),
        webhook_id=None,
        type=discord.MessageType.default,
        channel=discord.Object(id=2),
        guild=discord.Object(id=1),
        content="hello <@!4>",
        attachments=[],
    )
    await adapter.on_message(cast(discord.Message, message))
    assert received[-1].text == "hello "
    assert received[-1].guild_id == "1"
    assert received[-1].command is None
    message.channel = discord.Object(id=7)
    message.content = "hello"
    await adapter.on_message(cast(discord.Message, message))
    assert len(received) == 1
    message.content = "<@4> hello"
    await adapter.on_message(cast(discord.Message, message))
    assert received[-1].text == " hello"
    message.guild = None
    message.channel = dm_channel()
    message.content = "hello"
    await adapter.on_message(cast(discord.Message, message))
    assert received[-1].is_dm
    assert received[-1].guild_id is None
    count = len(received)
    message.author.bot = True
    await adapter.on_message(cast(discord.Message, message))
    message.author.bot = False
    message.webhook_id = 1
    await adapter.on_message(cast(discord.Message, message))
    message.webhook_id = None
    message.type = discord.MessageType.pins_add
    await adapter.on_message(cast(discord.Message, message))
    message.type = discord.MessageType.reply
    message.author.id = 4
    await adapter.on_message(cast(discord.Message, message))
    assert len(received) == count


async def test_uncached_interaction_dm_and_unknown_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter = make_adapter()
    received: list[InboundMessage] = []

    async def handler(msg: InboundMessage) -> None:
        received.append(msg)

    adapter._handler = handler
    raw: Any = discord.Interaction.__new__(discord.Interaction)
    raw._state = adapter._client._connection
    raw._client = adapter._client
    raw._from_data(
        {
            "id": "1",
            "type": 2,
            "token": "test",
            "version": 1,
            "application_id": "1",
            "attachment_size_limit": 1024,
            "channel": {"id": "2", "type": 1},
        }
    )
    assert isinstance(raw.channel, discord.DMChannel)
    await adapter._command(interaction(guild=None, channel=raw.channel), "queue", {})
    assert len(received) == 1
    assert received[0].is_dm

    partial = adapter._client.get_partial_messageable(2)
    group = discord.GroupChannel.__new__(discord.GroupChannel)
    group.id = 2
    for channel in (partial, group):
        event = interaction(guild=None, channel=channel)
        await adapter._command(event, "queue", {})
        event.delete_original_response.assert_awaited_once()
    assert len(received) == 1

    monkeypatch.setattr(type(adapter._client), "user", property(lambda _: discord.Object(id=4)))
    message = SimpleNamespace(
        id=5,
        author=SimpleNamespace(id=3, bot=False),
        webhook_id=None,
        type=discord.MessageType.default,
        channel=partial,
        guild=None,
        content="<@4> hello",
        attachments=[],
    )
    await adapter.on_message(cast(discord.Message, message))
    assert len(received) == 1


async def test_thread_messages_and_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(type(adapter._client), "user", property(lambda _: discord.Object(id=4)))
    thread = discord.Thread.__new__(discord.Thread)
    thread.id = 5
    thread.parent_id = 2
    received: list[InboundMessage] = []

    async def handler(msg: InboundMessage) -> None:
        received.append(msg)

    adapter._handler = handler
    message = SimpleNamespace(
        id=6,
        author=SimpleNamespace(id=3, bot=False),
        webhook_id=None,
        type=discord.MessageType.reply,
        channel=thread,
        guild=discord.Object(id=1),
        content="hello",
        attachments=[],
    )
    await adapter.on_message(cast(discord.Message, message))
    await adapter._command(interaction(channel=thread), "queue", {})
    assert [(msg.channel_id, msg.thread_id) for msg in received] == [("2", "5"), ("2", "5")]
    message.channel = discord.GroupChannel.__new__(discord.GroupChannel)
    message.guild = None
    await adapter.on_message(cast(discord.Message, message))
    event = interaction(guild=None, channel=message.channel)
    await adapter._command(event, "queue", {})
    event.delete_original_response.assert_awaited_once()
    assert len(received) == 2


async def test_send_edit_and_dm(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    destination = Destination()
    paths: list[str] = []

    async def channel(channel_id: str) -> discord.abc.Messageable:
        paths.append(channel_id)
        return cast(discord.abc.Messageable, destination)

    monkeypatch.setattr(adapter, "_channel", channel)
    ref = await adapter.send("2", f"{adapter.mention('discord:3')} <@4> @everyone", thread_id="5")
    sent = destination.messages[-1]
    assert ref == MessageRef("discord", "2", "8", "5")
    assert paths[-1] == "5"
    assert sent.content == "<@3> <@4> @everyone"
    assert sent.kwargs["allowed_mentions"].to_dict() == {"users": [3], "parse": []}
    assert sent.kwargs["suppress_embeds"]
    await adapter.edit(ref, "😀" * 1001)
    assert len(sent.edits) == 1
    edit = sent.edits[-1]
    assert edit["captured"][1] == ("😀" * 1001).encode()
    assert set(edit) == {"content", "attachments", "allowed_mentions", "captured"}
    await adapter.edit(ref, "short")
    assert len(sent.edits) == 2
    assert sent.edits[-1]["content"] == "short"
    assert set(sent.edits[-1]) == {"content", "allowed_mentions"}
    await adapter.send("2", "")
    assert destination.messages[-1].content
    await adapter.send("2", "😀" * 1001)
    assert destination.messages[-1].file == ("message.txt", ("😀" * 1001).encode())
    await adapter.send_file("2", "../a\u202etxt", b"x", caption="<@4>")
    assert destination.messages[-1].file == ("atxt", b"x")
    assert destination.messages[-1].kwargs["allowed_mentions"].to_dict() == {
        "users": [],
        "parse": [],
    }
    await adapter.send_file("2", "caption.txt", b"x", caption="😀" * 1001)
    assert destination.messages[-1].files == [
        ("caption.txt", b"x"),
        ("_caption.txt", ("😀" * 1001).encode()),
    ]

    async def user(principal: str) -> discord.User:
        if principal == "bad":
            raise ValueError
        return cast(discord.User, destination)

    monkeypatch.setattr(adapter, "_user", user)
    assert await adapter.send_dm("discord:3", "hello")
    assert await adapter.send_dm("discord:3", "😀" * 1001)
    assert destination.messages[-1].file == ("message.txt", ("😀" * 1001).encode())
    assert await adapter.send_dm_file("discord:3", "../a", b"body")
    assert not await adapter.send_dm("bad", "hello")
    assert not await adapter.send_dm_file("bad", "a", b"body")


async def test_dm_failures_and_cancellation(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = make_adapter()
    user = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("secret")))
    monkeypatch.setattr(adapter, "_user", AsyncMock(return_value=user))
    assert not await adapter.send_dm("discord:3", "secret")
    assert not await adapter.send_dm_file("discord:3", "a", b"secret")
    assert "secret" not in caplog.text
    assert "discord:3" not in caplog.text
    user.send.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await adapter.send_dm("discord:3", "secret")
    with pytest.raises(asyncio.CancelledError):
        await adapter.send_dm_file("discord:3", "a", b"secret")


async def test_edit_requires_partial_message(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(adapter, "_channel", AsyncMock(return_value=object()))
    with pytest.raises(ValueError, match="編集"):
        await adapter.edit(MessageRef("discord", "2", "8"), "text")


async def test_user_lookup_and_invalid_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    user = cast(discord.User, discord.Object(id=3))
    fetch = AsyncMock(return_value=user)
    monkeypatch.setattr(adapter._client, "get_user", lambda _: user)
    monkeypatch.setattr(adapter._client, "fetch_user", fetch)
    assert await adapter._user("discord:3") is user
    fetch.assert_not_awaited()
    monkeypatch.setattr(adapter._client, "get_user", lambda _: None)
    assert await adapter._user("discord:3") is user
    fetch.assert_awaited_once_with(3)
    for principal in ("bad", "discord:0", f"discord:{2**64}"):
        with pytest.raises(ValueError, match="主体 ID"):
            await adapter._user(principal)


async def test_approval_destination_and_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    destination = Destination(guild=SimpleNamespace(filesize_limit=7))
    observed: list[tuple[float, int]] = []

    async def channel(channel_id: str) -> discord.abc.Messageable:
        assert channel_id == "5"
        return cast(discord.abc.Messageable, destination)

    async def ask(
        dest: discord.abc.Messageable,
        req: Any,
        *,
        eligible: frozenset[str],
        file_size_limit: int,
    ) -> ApprovalResult:
        observed.append((req.timeout_sec, file_size_limit))
        return ApprovalResult("denied")

    monkeypatch.setattr(adapter, "_channel", channel)
    monkeypatch.setattr(views, "request_approval", ask)
    result = await adapter.request_approval(
        "2", request(), eligible=frozenset({"discord:3"}), thread_id="5"
    )
    assert result.decision == "denied"
    assert 0 < observed[0][0] <= 10
    assert observed[0][1] == 7
    destination.guild = None
    await adapter.request_approval("2", request(), eligible=frozenset({"discord:3"}), thread_id="5")
    assert observed[1][1] == discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES

    async def fail_ask(*args: Any, **kwargs: Any) -> ApprovalResult:
        raise TimeoutError

    monkeypatch.setattr(views, "request_approval", fail_ask)
    result = await adapter.request_approval("2", request(), eligible=frozenset(), thread_id="5")
    assert result.decision == "denied"

    async def fail(channel_id: str) -> discord.abc.Messageable:
        raise ValueError

    monkeypatch.setattr(adapter, "_channel", fail)
    result = await adapter.request_approval("2", request(), eligible=frozenset())
    assert result.decision == "denied"

    entered = asyncio.Event()

    async def blocked(channel_id: str) -> discord.abc.Messageable:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError

    monkeypatch.setattr(adapter, "_channel", blocked)
    assert (
        await adapter.request_approval("2", request(timeout_sec=0.01), eligible=frozenset())
    ).decision == "timeout"
    entered.clear()
    task = asyncio.create_task(adapter.request_approval("2", request(), eligible=frozenset()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_approval_expired_after_channel_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(adapter, "_channel", AsyncMock(return_value=Destination()))
    result = await adapter.request_approval("2", request(timeout_sec=0), eligible=frozenset())
    assert result.decision == "timeout"


@pytest.mark.parametrize("view_first", [False, True])
async def test_view_and_interaction_event_do_not_double_respond(view_first: bool) -> None:
    adapter = make_adapter()
    destination = FakeDestination()
    task = asyncio.create_task(
        views.request_approval(
            destination.destination(),
            request(),
            eligible=frozenset({"discord:2"}),
            file_size_limit=100,
        )
    )
    _, view = await destination.buttons()
    button = view.children[0]
    assert isinstance(button, discord.ui.Button)
    event = FakeInteraction(2)
    event.type = discord.InteractionType.component
    event.data = {"custom_id": button.custom_id}
    if view_first:
        await button.callback(event.interaction())
        await adapter.on_interaction(event.interaction())
    else:
        await adapter.on_interaction(event.interaction())
        await button.callback(event.interaction())
    assert len(event.response.messages) == 1
    assert (await task).decision == "approved"
    stale = interaction()
    stale.data = {"custom_id": button.custom_id}
    await adapter.on_interaction(stale)
    assert stale.response.messages[0][0] == "この承認は無効です"


async def test_stale_response_already_sent_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    event = interaction()
    event.data = {"custom_id": views.APPROVAL_CUSTOM_ID_PREFIX + "old"}

    async def fail(text: str, **kwargs: Any) -> None:
        raise discord.InteractionResponded(event)

    monkeypatch.setattr(event.response, "send_message", fail)
    await adapter.on_interaction(event)


async def test_unrelated_interactions_are_ignored() -> None:
    adapter = make_adapter()
    event = interaction()
    event.type = discord.InteractionType.application_command
    await adapter.on_interaction(event)
    event.type = discord.InteractionType.component
    await adapter.on_interaction(event)
    event.data = {"custom_id": "other"}
    await adapter.on_interaction(event)
    assert not event.response.messages


async def test_channel_cache_and_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    channel = adapter._client.get_partial_messageable(2)
    fetch = AsyncMock(return_value=channel)
    monkeypatch.setattr(adapter._client, "fetch_channel", fetch)
    monkeypatch.setattr(adapter._client, "get_channel", lambda _: channel)
    assert await adapter._channel("2") is channel
    fetch.assert_not_awaited()
    monkeypatch.setattr(adapter._client, "get_channel", lambda _: None)
    assert await adapter._channel("2") is channel
    fetch.assert_awaited_once_with(2)
    monkeypatch.setattr(adapter._client, "get_channel", lambda _: discord.Object(id=2))
    with pytest.raises(ValueError, match="チャンネル"):
        await adapter._channel("2")


async def test_start_and_fatal(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = make_adapter()
    gate = asyncio.Event()
    fatal = asyncio.Event()
    adapter.on_fatal = fatal.set
    monkeypatch.setattr(adapter._client, "login", AsyncMock())
    monkeypatch.setattr(adapter._client, "close", AsyncMock())
    monkeypatch.setattr(adapter._client, "wait_until_ready", AsyncMock())

    async def connect() -> None:
        await gate.wait()

    monkeypatch.setattr(adapter._client, "connect", connect)
    monkeypatch.setattr(adapter.tree, "sync", AsyncMock(return_value=[]))
    with caplog.at_level("INFO", logger=module.__name__):
        await adapter.start(AsyncMock())
    assert [record.getMessage() for record in caplog.records] == ["Discord に接続しました"]
    gate.set()
    async with asyncio.timeout(1):
        await fatal.wait()
    await adapter.stop()
    await adapter.stop()


async def test_start_failure_hides_token(monkeypatch: pytest.MonkeyPatch, caplog: Any) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(adapter._client, "login", AsyncMock(side_effect=RuntimeError("dummy")))
    close = AsyncMock()
    monkeypatch.setattr(adapter._client, "close", close)
    with pytest.raises(AdapterStartError) as error:
        await adapter.start(AsyncMock())
    assert "dummy" not in str(error.value)
    assert "dummy" not in caplog.text
    assert "RuntimeError" in caplog.text
    close.assert_awaited()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (discord.LoginFailure("dummy"), "トークン"),
        (discord.PrivilegedIntentsRequired(None), "Message Content Intent"),
        (TimeoutError("dummy"), "時間切れ"),
        (RuntimeError("dummy"), "起動"),
    ],
)
async def test_start_failure_types(
    failure: Exception, reason: str, monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(adapter._client, "login", AsyncMock(side_effect=failure))
    close = AsyncMock()
    monkeypatch.setattr(adapter._client, "close", close)
    with pytest.raises(AdapterStartError, match=reason) as error:
        await adapter.start(AsyncMock())
    assert "dummy" not in str(error.value)
    assert "dummy" not in caplog.text
    close.assert_awaited_once()


@pytest.mark.parametrize("after_ready", [False, True])
async def test_connection_failure_type(after_ready: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    syncing = asyncio.Event()
    monkeypatch.setattr(adapter._client, "login", AsyncMock())
    monkeypatch.setattr(adapter._client, "close", AsyncMock())

    async def connect() -> None:
        if after_ready:
            await syncing.wait()
        raise discord.PrivilegedIntentsRequired(None)

    async def ready() -> None:
        if not after_ready:
            await asyncio.Event().wait()

    async def sync() -> None:
        syncing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter._client, "connect", connect)
    monkeypatch.setattr(adapter._client, "wait_until_ready", ready)
    monkeypatch.setattr(adapter, "_sync", sync)
    with pytest.raises(AdapterStartError, match="Message Content Intent"):
        await adapter.start(AsyncMock())
    assert adapter._connection is None


async def test_start_sync_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(adapter._client, "login", AsyncMock())
    monkeypatch.setattr(adapter._client, "close", AsyncMock())
    monkeypatch.setattr(adapter._client, "wait_until_ready", AsyncMock())
    monkeypatch.setattr(adapter.tree, "sync", AsyncMock(side_effect=RuntimeError("dummy")))

    async def connect() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter._client, "connect", connect)
    with pytest.raises(AdapterStartError, match="同期"):
        await adapter.start(AsyncMock())
    assert adapter._connection is None


async def test_start_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    entered = asyncio.Event()

    async def login(token: str) -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter._client, "login", login)
    close = AsyncMock()
    monkeypatch.setattr(adapter._client, "close", close)
    task = asyncio.create_task(adapter.start(AsyncMock()))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    close.assert_awaited_once()


async def test_tree_error_response(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    event = interaction()
    error = discord.app_commands.AppCommandError("secret")
    await adapter._tree_error(event, error)
    assert event.response.messages[0][1]["ephemeral"] is True
    await adapter._tree_error(event, error)
    assert len(event.response.messages) == 1
    event = interaction()
    monkeypatch.setattr(
        event.response, "send_message", AsyncMock(side_effect=discord.InteractionResponded(event))
    )
    await adapter._tree_error(event, error)


async def test_sync_continues_after_guild_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = make_adapter(guilds=["1", "2"])
    calls: list[int | None] = []

    async def sync(*, guild: Any = None) -> list[Any]:
        calls.append(None if guild is None else guild.id)
        if guild is not None and guild.id == 1:
            raise RuntimeError("secret")
        return []

    monkeypatch.setattr(adapter.tree, "sync", sync)
    await adapter._sync()
    assert calls == [1, 2, None]
    assert "1 番目" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text


async def test_sync_global_failure_after_guild_success(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    adapter = make_adapter()

    async def sync(*, guild: Any = None) -> list[Any]:
        if guild is None:
            raise RuntimeError("secret")
        return []

    monkeypatch.setattr(adapter.tree, "sync", sync)
    await adapter._sync()
    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text


async def test_all_sync_targets_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter(dm=False)

    async def sync(*, guild: Any = None) -> list[Any]:
        if guild is not None:
            raise RuntimeError("error")
        return []

    monkeypatch.setattr(adapter.tree, "sync", sync)
    with pytest.raises(module._SyncError, match="同期"):
        await adapter._sync()


async def test_connection_ends_before_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(adapter._client, "login", AsyncMock())
    monkeypatch.setattr(adapter._client, "close", AsyncMock())
    monkeypatch.setattr(adapter._client, "connect", AsyncMock())

    async def wait_ready() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter._client, "wait_until_ready", wait_ready)
    with pytest.raises(AdapterStartError, match="起動"):
        await adapter.start(AsyncMock())
    assert adapter._connection is None


async def test_stop_does_not_report_fatal(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    called = False

    def fatal() -> None:
        nonlocal called
        called = True

    adapter.on_fatal = fatal
    monkeypatch.setattr(adapter._client, "login", AsyncMock())
    monkeypatch.setattr(adapter._client, "close", AsyncMock())
    monkeypatch.setattr(adapter._client, "wait_until_ready", AsyncMock())
    monkeypatch.setattr(adapter.tree, "sync", AsyncMock(return_value=[]))

    async def connect() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter._client, "connect", connect)
    await adapter.start(AsyncMock())
    await adapter.stop()
    assert not called


async def test_handler_failure_does_not_log_text(caplog: pytest.LogCaptureFixture) -> None:
    adapter = make_adapter()

    async def handler(msg: InboundMessage) -> None:
        raise RuntimeError(msg.text)

    adapter._handler = handler
    msg = InboundMessage("discord", "discord:3", "2", None, "1", "secret")
    await adapter._dispatch(msg)
    assert "secret" not in caplog.text
    assert "受信の処理に失敗" in caplog.text


async def test_dispatch_ignores_messages_after_stop() -> None:
    adapter = make_adapter()
    handler = AsyncMock()
    msg = InboundMessage("discord", "discord:3", "2", None, "1", "")
    await adapter._dispatch(msg)
    adapter._handler = handler
    adapter._stopping = True
    await adapter._dispatch(msg)
    handler.assert_not_awaited()


async def test_start_timeout_cleans_up(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(module, "_START_TIMEOUT", 0.01)

    async def login(token: str) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(adapter._client, "login", login)
    close = AsyncMock()
    monkeypatch.setattr(adapter._client, "close", close)
    with pytest.raises(AdapterStartError, match="起動"):
        await adapter.start(AsyncMock())
    close.assert_awaited_once()


async def test_stop_waits_for_inflight_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    entered, release = asyncio.Event(), asyncio.Event()
    closed = asyncio.Event()
    waiting = asyncio.Event()
    wait = asyncio.wait

    async def observe_wait(*args: Any, **kwargs: Any) -> Any:
        waiting.set()
        return await wait(*args, **kwargs)

    async def handler(msg: InboundMessage) -> None:
        entered.set()
        await release.wait()

    async def close() -> None:
        closed.set()

    adapter._handler = handler
    monkeypatch.setattr(adapter._client, "close", close)
    monkeypatch.setattr(asyncio, "wait", observe_wait)
    msg = InboundMessage("discord", "discord:3", "2", None, "1", "")
    handling = asyncio.create_task(adapter._dispatch(msg))
    await entered.wait()
    stopping = asyncio.create_task(adapter.stop())
    await waiting.wait()
    assert not closed.is_set()
    release.set()
    await stopping
    await handling
    assert closed.is_set()


async def test_stop_cancels_handler_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    entered = asyncio.Event()

    async def handler(msg: InboundMessage) -> None:
        entered.set()
        await asyncio.Event().wait()

    adapter._handler = handler
    monkeypatch.setattr(module, "_STOP_TIMEOUT", 0)
    monkeypatch.setattr(adapter._client, "close", AsyncMock())
    msg = InboundMessage("discord", "discord:3", "2", None, "1", "")
    handling = asyncio.create_task(adapter._dispatch(msg))
    await entered.wait()
    await adapter.stop()
    with pytest.raises(asyncio.CancelledError):
        await handling


@pytest.mark.parametrize("phase", ["defer", "delete"])
async def test_stop_waits_for_entire_command(phase: str, monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    entered, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    event = interaction()

    async def blocked(*args: Any, **kwargs: Any) -> None:
        entered.set()
        await release.wait()

    async def close() -> None:
        closed.set()

    adapter._handler = AsyncMock()
    monkeypatch.setattr(adapter._client, "close", close)
    if phase == "defer":
        event.response.defer = blocked
    else:
        event.delete_original_response = blocked
    command = asyncio.create_task(adapter._command(event, "queue", {}))
    await entered.wait()
    stopping = asyncio.create_task(adapter.stop())
    await asyncio.sleep(0)
    assert not closed.is_set()
    release.set()
    await stopping
    await command
    assert closed.is_set()
    assert not adapter._tasks


async def test_stop_waits_for_cancelled_handler_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    entered, cleanup, release, closed = (asyncio.Event() for _ in range(4))

    async def handler(msg: InboundMessage) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleanup.set()
            await release.wait()

    async def close() -> None:
        closed.set()

    adapter._handler = handler
    monkeypatch.setattr(module, "_STOP_TIMEOUT", 0)
    monkeypatch.setattr(adapter._client, "close", close)
    command = asyncio.create_task(adapter._command(interaction(), "queue", {}))
    await entered.wait()
    stopping = asyncio.create_task(adapter.stop())
    await cleanup.wait()
    assert not closed.is_set()
    release.set()
    await stopping
    with pytest.raises(asyncio.CancelledError):
        await command
    assert closed.is_set()


async def test_stop_bounds_cancelled_handler_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    entered, cleanup, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def handler(msg: InboundMessage) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cleanup.set()
            await release.wait()

    adapter._handler = handler
    monkeypatch.setattr(module, "_STOP_TIMEOUT", 0)
    monkeypatch.setattr(module, "_CANCEL_TIMEOUT", 0.01)
    monkeypatch.setattr(adapter._client, "close", AsyncMock())
    command = asyncio.create_task(adapter._command(interaction(), "queue", {}))
    await entered.wait()
    async with asyncio.timeout(1):
        await adapter.stop()
    assert cleanup.is_set()
    assert not command.done()
    release.set()
    await command


async def test_handler_can_stop_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    monkeypatch.setattr(adapter._client, "close", AsyncMock())

    async def handler(msg: InboundMessage) -> None:
        await adapter.stop()

    adapter._handler = handler
    async with asyncio.timeout(1):
        await adapter._command(interaction(), "queue", {})
    assert not adapter._tasks


def _agent_group(adapter: DiscordAdapter) -> Any:
    group = adapter.tree.get_command("tg", guild=discord.Object(id=1))
    assert isinstance(group, discord.app_commands.Group)
    return group.get_command("agent")


async def test_agent_commands_are_added_only_when_enabled() -> None:
    adapter = make_adapter()
    before = adapter.tree.get_command("tg", guild=discord.Object(id=1))
    assert isinstance(before, discord.app_commands.Group)
    names = [c.name for c in before.commands]
    assert _agent_group(adapter) is None

    adapter.enable_agent_commands(["tsumugi", "docs"])
    adapter.enable_agent_commands(["tsumugi", "docs"])  # 2 回目は何もしない
    group = _agent_group(adapter)
    assert isinstance(group, discord.app_commands.Group)
    assert [c.name for c in group.commands] == ["start", "status", "stop", "resume", "close"]
    assert [c.name for c in before.commands] == [*names, "agent"]
    start = group.get_command("start")
    assert isinstance(start, discord.app_commands.Command)
    workspace = start.get_parameter("workspace")
    assert workspace is not None
    assert [c.value for c in workspace.choices] == ["tsumugi", "docs"]
    # DM のコマンドには足さない
    dm = adapter.tree.get_command("tg")
    assert isinstance(dm, discord.app_commands.Group)
    assert dm.get_command("agent") is None


async def test_agent_commands_without_choices_when_too_many() -> None:
    adapter = make_adapter()
    adapter.enable_agent_commands([f"w{i}" for i in range(26)])
    start = _agent_group(adapter).get_command("start")
    workspace = start.get_parameter("workspace")
    assert workspace is not None
    assert workspace.choices == []


async def test_agent_command_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    adapter.enable_agent_commands(["tsumugi"])
    command = AsyncMock()
    monkeypatch.setattr(adapter, "_command", command)
    group = _agent_group(adapter)
    event = object()
    await group.get_command("start").callback(event, "tsumugi", "指示")
    assert command.await_args is not None
    assert list(command.await_args.args) == [
        event,
        "agent",
        {"action": "start", "workspace": "tsumugi"},
        "指示",
    ]
    for action in ("status", "stop", "resume"):
        await group.get_command(action).callback(event)
        assert list(command.await_args.args) == [event, "agent", {"action": action}]
    await group.get_command("close").callback(event, "abc", True)
    assert list(command.await_args.args) == [
        event,
        "agent",
        {"action": "close", "abandon": True, "session_id": "abc"},
    ]


async def test_create_thread_and_react(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = make_adapter()
    channel = AsyncMock(spec=discord.TextChannel)
    channel.create_thread.return_value = SimpleNamespace(id=77)
    partial = SimpleNamespace(add_reaction=AsyncMock())
    channel.get_partial_message = lambda ident: partial if ident == 8 else None
    monkeypatch.setattr(adapter, "_channel", AsyncMock(return_value=channel))

    assert await adapter.create_thread("2", "n" * 200) == "77"
    assert channel.create_thread.await_args.kwargs["name"] == "n" * 100
    await adapter.react("2", "8", "👀", thread_id="77")
    partial.add_reaction.assert_awaited_once_with("👀")

    monkeypatch.setattr(adapter, "_channel", AsyncMock(return_value=object()))
    with pytest.raises(ValueError, match="スレッドを作れません"):
        await adapter.create_thread("2", "n")
    with pytest.raises(ValueError, match="リアクション"):
        await adapter.react("2", "8", "👀")
