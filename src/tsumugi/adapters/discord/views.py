"""Discord の承認画面。"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Literal

import discord

from tsumugi.adapters.discord.formatting import (
    discord_length,
    mention,
    prepare_mentions,
    safe_filename,
    safe_summary,
)
from tsumugi.core.types import ApprovalFile, ApprovalRequest, ApprovalResult, PrincipalId

logger = logging.getLogger(__name__)

APPROVAL_CUSTOM_ID_PREFIX = "tsumugi:approval:"
# 結果行を追記しても Discord の上限を超えないようにする。
_MESSAGE_LIMIT = 1800
_FILES_PER_MESSAGE = 10
_CLEANUP_TIMEOUT = 2.0
_PROCESSED_LIMIT = 4096
_active_ids: set[str] = set()
_processed_ids: OrderedDict[int, None] = OrderedDict()


def is_approval_custom_id(custom_id: str) -> bool:
    """再起動前を含む承認ボタンかを判定する。"""
    return custom_id.startswith(APPROVAL_CUSTOM_ID_PREFIX)


def is_active_approval(custom_id: str) -> bool:
    return custom_id in _active_ids


def was_handled(interaction_id: int) -> bool:
    return interaction_id in _processed_ids


def _record_interaction(interaction_id: int) -> None:
    _processed_ids[interaction_id] = None
    _processed_ids.move_to_end(interaction_id)
    if len(_processed_ids) > _PROCESSED_LIMIT:
        _processed_ids.popitem(last=False)


def _single_line(text: str) -> str:
    safe, _ = safe_summary(text)
    return safe.replace("\n", r"\u000a").replace("\t", r"\u0009")


def _middle_omitted(text: str, limit: int) -> str:
    atoms = re.findall(
        r"\\u[dD][89aAbB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}"
        r"|\\u[0-9a-fA-F]{4}|[\ud800-\udbff][\udc00-\udfff]|.",
        text,
        re.DOTALL,
    )
    marker = f"…({len(text)} 文字を省略)…"
    budget = limit - discord_length(marker)
    if budget < 0:
        raise ValueError("承認画面の基本情報が長すぎます")
    head_budget = budget * 2 // 3
    head: list[str] = []
    tail: list[str] = []
    used = 0
    for atom in atoms:
        size = discord_length(atom)
        if used + size > head_budget:
            break
        head.append(atom)
        used += size
    remaining = budget - used
    for atom in reversed(atoms[len(head) :]):
        size = discord_length(atom)
        if size > remaining:
            break
        tail.append(atom)
        remaining -= size
    first = "".join(head)
    last = "".join(reversed(tail))
    omitted = len(text) - len(first) - len(last)
    return f"{first}…({omitted} 文字を省略)…{last}"


class ApprovalView(discord.ui.View):
    """期限と資格を確認し、最初の結果だけを確定する。"""

    def __init__(self, eligible: frozenset[PrincipalId], deadline: float) -> None:
        super().__init__(timeout=None)
        self.eligible = eligible
        self.deadline = deadline
        self.result: asyncio.Future[ApprovalResult] = asyncio.get_running_loop().create_future()
        self.status = "承認待ち"
        token = secrets.token_hex(8)
        self.add_item(_DecisionButton(True, token))
        self.add_item(_DecisionButton(False, token))
        self._custom_ids = {
            item.custom_id
            for item in self.children
            if isinstance(item, discord.ui.Button) and item.custom_id is not None
        }
        _active_ids.update(self._custom_ids)

    def finish(self, result: ApprovalResult, status: str) -> None:
        if self.result.done():
            return
        self.status = status
        self.result.set_result(result)
        _active_ids.difference_update(self._custom_ids)
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        self.stop()

    async def decide(self, interaction: discord.Interaction[discord.Client], approve: bool) -> None:
        _record_interaction(interaction.id)
        principal = f"discord:{interaction.user.id}"
        if self.result.done():
            text = "この承認は無効です"
        elif asyncio.get_running_loop().time() >= self.deadline:
            self.finish(ApprovalResult("timeout"), "時間切れ")
            text = "この承認は時間切れです"
        elif principal not in self.eligible:
            text = "この承認を操作する資格がありません"
        else:
            decision: Literal["approved", "denied"] = "approved" if approve else "denied"
            action = "承認" if approve else "拒否"
            when = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
            self.finish(ApprovalResult(decision, principal), f"{action}: {principal} ({when})")
            text = f"{action}しました"
        try:
            await interaction.response.send_message(
                text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException, discord.InteractionResponded:
            logger.warning("承認ボタンへの応答に失敗しました")


class _DecisionButton(discord.ui.Button[ApprovalView]):
    def __init__(self, approve: bool, token: str) -> None:
        action = "approve" if approve else "deny"
        super().__init__(
            label="承認" if approve else "拒否",
            style=discord.ButtonStyle.success if approve else discord.ButtonStyle.danger,
            custom_id=f"{APPROVAL_CUSTOM_ID_PREFIX}{token}:{action}",
        )
        self.approve = approve

    async def callback(self, interaction: discord.Interaction[discord.Client]) -> None:
        if self.view is not None:
            await self.view.decide(interaction, self.approve)


async def _update(message: discord.Message, content: str, view: ApprovalView) -> None:
    try:
        await message.edit(
            content=f"{content}\n結果: {view.status}",
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
            suppress=True,
        )
    except Exception:
        logger.warning("承認画面の更新に失敗しました")


async def _delete(messages: list[discord.Message]) -> None:
    for message in reversed(messages):
        try:
            await message.delete()
        except Exception:
            logger.warning("承認画面の削除に失敗しました")


async def _settle_send(task: asyncio.Task[None] | None) -> None:
    if task is None:
        return
    try:
        async with asyncio.timeout(_CLEANUP_TIMEOUT):
            await asyncio.shield(task)
    except TimeoutError:
        task.cancel()
        logger.warning("承認画面の送信終了を確認できませんでした")
    except Exception:
        logger.warning("承認画面の送信に失敗しました")


async def _bounded_cleanup(
    messages: list[discord.Message], content: str, view: ApprovalView, *, delete: bool
) -> None:
    try:
        async with asyncio.timeout(_CLEANUP_TIMEOUT):
            if messages and not delete:
                await _update(messages[-1], content, view)
            if delete:
                await _delete(messages)
    except TimeoutError:
        logger.warning("承認画面の後始末が時間切れになりました")


def _caption(heading: str, names: list[str]) -> str:
    """承認資料の説明文。長いファイル名は中央を省略して、Discord の上限に収める。"""
    shown = [_single_line(name) for name in names]
    # 1 行は、ファイル名のほかにバッククォート 2 つと改行
    if discord_length(heading) + sum(discord_length(n) + 3 for n in shown) > _MESSAGE_LIMIT:
        limit = (_MESSAGE_LIMIT - discord_length(heading)) // len(shown) - 3
        shown = [_middle_omitted(n, limit) if discord_length(n) > limit else n for n in shown]
    return heading + "\n".join(f"`{name}`" for name in shown)


def _batches(files: list[ApprovalFile], size_limit: int) -> list[list[ApprovalFile]]:
    batches: list[list[ApprovalFile]] = []
    current: list[ApprovalFile] = []
    size = 0
    for file in files:
        if len(file.data) > size_limit:
            raise ValueError("承認ファイルがサイズ上限を超えています")
        if current and (len(current) == _FILES_PER_MESSAGE or size + len(file.data) > size_limit):
            batches.append(current)
            current = []
            size = 0
        current.append(file)
        size += len(file.data)
    if current:
        batches.append(current)
    return batches


async def request_approval(
    destination: discord.abc.Messageable,
    request: ApprovalRequest,
    *,
    eligible: frozenset[PrincipalId],
    file_size_limit: int,
) -> ApprovalResult:
    """送信先に承認を求め、期限内の最初の結果を返す。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + request.timeout_sec
    view = ApprovalView(eligible, deadline)
    messages: list[discord.Message] = []
    content = ""
    button_sent = False
    send_task: asyncio.Task[None] | None = None
    identity = (
        f"タスク: `{_single_line(request.task_id[:8])}` "
        f"承認: `{_single_line(request.approval_id[:8])}`"
    )

    async def send_files(batch: list[ApprovalFile], number: int, total: int) -> None:
        uploads = [discord.File(io.BytesIO(file.data), filename=file.filename) for file in batch]
        try:
            caption = _caption(
                f"{identity}\n承認資料 {number}/{total}:\n", [file.filename for file in batch]
            )
            sent = await destination.send(
                caption,
                files=uploads,
                allowed_mentions=discord.AllowedMentions.none(),
                suppress_embeds=True,
            )
            messages.append(sent)
        finally:
            for upload in uploads:
                upload.close()

    async def send_buttons(allowed: discord.AllowedMentions) -> None:
        nonlocal button_sent
        sent = await destination.send(
            content, view=view, allowed_mentions=allowed, suppress_embeds=True
        )
        messages.append(sent)
        button_sent = True

    try:
        async with asyncio.timeout_at(deadline):
            if not eligible or file_size_limit <= 0:
                raise ValueError("承認者またはファイルサイズ上限が不正です")
            notifications, allowed = prepare_mentions(
                " ".join(mention(p) for p in sorted(eligible))
            )
            summary, changed = safe_summary(request.summary)
            header = (
                f"{identity}\n"
                f"{notifications}\n"
                f"ツール: `{_single_line(request.call.name)}`\n"
                f"レベル: L{int(request.level)}\n"
                f"依頼者: `{_single_line(request.requester)}`\n"
                f"期限: <t:{int(time.time() + request.timeout_sec)}:F>\n"
            )
            summary_header = "要約:\n```\n"
            suffix = "\n```"
            notice = "**要約は変更または省略しています。必ず添付の全文を確認してください。**\n"
            base_length = discord_length(header + summary_header + suffix)
            if base_length > _MESSAGE_LIMIT:
                raise ValueError("承認画面の基本情報が長すぎます")
            truncated = discord_length(summary) + base_length > _MESSAGE_LIMIT
            if changed or truncated:
                available = _MESSAGE_LIMIT - discord_length(
                    header + summary_header + suffix + notice
                )
                if available < 0:
                    raise ValueError("承認画面の基本情報が長すぎます")
                if discord_length(summary) > available:
                    summary = _middle_omitted(summary, available)
                header += notice
            content = header + summary_header + summary + suffix

            files: list[ApprovalFile] = []
            if changed or truncated:
                files.append(
                    ApprovalFile("summary.txt", request.summary.encode("utf-8", "surrogatepass"))
                )
            if request.full_text is not None:
                files.append(
                    ApprovalFile("full.txt", request.full_text.encode("utf-8", "surrogatepass"))
                )
            files.extend(request.files)
            named = [
                ApprovalFile(f"{index:03d}-{safe_filename(file.filename, limit=90)}", file.data)
                for index, file in enumerate(files, 1)
            ]
            batches = _batches(named, file_size_limit)
            for number, batch in enumerate(batches, 1):
                if loop.time() >= deadline:
                    raise TimeoutError
                send_task = asyncio.create_task(send_files(batch, number, len(batches)))
                await asyncio.shield(send_task)
                send_task = None
            if loop.time() >= deadline:
                raise TimeoutError
            send_task = asyncio.create_task(send_buttons(allowed))
            await asyncio.shield(send_task)
            send_task = None
            result = await asyncio.shield(view.result)
        await _bounded_cleanup(messages, content, view, delete=False)
        return result
    except asyncio.CancelledError:
        status = "時間切れ" if loop.time() >= deadline else "取り消し"
        view.finish(ApprovalResult("timeout" if status == "時間切れ" else "denied"), status)
        await _settle_send(send_task)
        await _bounded_cleanup(messages, content, view, delete=not button_sent)
        raise
    except TimeoutError:
        view.finish(ApprovalResult("timeout"), "時間切れ")
        await _settle_send(send_task)
        await _bounded_cleanup(messages, content, view, delete=not button_sent)
        return ApprovalResult("timeout")
    except Exception:
        logger.warning("承認要求を送れなかったため拒否しました")
        view.finish(ApprovalResult("denied"), "取り消し")
        await _bounded_cleanup(messages, content, view, delete=True)
        return ApprovalResult("denied")
