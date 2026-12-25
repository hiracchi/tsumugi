"""1 件のタスクの実行: 添付、クラウドの承認、履歴、AgentLoop、回答の送信。"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Literal

from tsumugi.adapters.base import Adapter
from tsumugi.core.agent import AgentLoop
from tsumugi.core.approval import ApprovalService
from tsumugi.core.attachments import AttachmentError, AttachmentProcessor, LoadedAttachment
from tsumugi.core.audit import AuditLog
from tsumugi.core.auth import Authorizer
from tsumugi.core.bodylog import BodyLog
from tsumugi.core.isolation import history_key
from tsumugi.core.llm.base import LLMError, LLMProvider
from tsumugi.core.llm.presets import LLMSession, Preset, PresetRegistry
from tsumugi.core.queue import Job, TaskQueue
from tsumugi.core.store.repos import HistoryRepo
from tsumugi.core.types import ApprovalFile, Level, ToolCall, ToolContext

logger = logging.getLogger(__name__)

_FINISHED_MESSAGES = {
    "cancelled": "取り消しました",
    "killed": "強制終了しました",
    "interrupted": "中断しました。必要なら、もう一度投入してください",
}


async def deliver(adapter: Adapter, job: Job, text: str) -> None:
    """受付の応答を置き換える。長ければ添付にする。"""
    msg = job.msg
    body = text if len(text) <= adapter.max_message_chars else "回答が長いので、添付します。"
    edited = False
    if job.ack is not None:
        try:
            await adapter.edit(job.ack, body)
            edited = True
        except Exception:
            logger.warning("メッセージを編集できないので、新しく送ります", exc_info=True)
    if not edited:
        await adapter.send(msg.channel_id, body, thread_id=msg.thread_id)
    if body != text:
        await adapter.send_file(
            msg.channel_id,
            f"reply-{job.id}.md",
            text.encode("utf-8", "replace"),
            thread_id=msg.thread_id,
        )


def _approval_files(attachments: list[LoadedAttachment]) -> tuple[ApprovalFile, ...]:
    """クラウドに送る添付を、承認者が確認できる形にする。"""
    files: list[ApprovalFile] = []
    for item in attachments:
        files.append(ApprovalFile(item.filename, item.data))
        if item.kind == "pdf" and item.text is not None:
            # LLM に送るのは抽出したテキストで、見た目にない文字を含みうる
            files.append(ApprovalFile(f"{item.filename}.txt", item.text.encode("utf-8", "replace")))
    return tuple(files)


class TaskRunner:
    def __init__(
        self,
        *,
        adapters: Mapping[str, Adapter],
        agent: AgentLoop,
        approvals: ApprovalService,
        audit: AuditLog,
        auth: Authorizer,
        bodylog: BodyLog,
        history: HistoryRepo,
        isolation: Literal["user", "user_thread"],
        presets: PresetRegistry,
        providers: Mapping[str, LLMProvider],
        attachments: AttachmentProcessor,
        queue: TaskQueue,
    ) -> None:
        self._adapters = adapters
        self._agent = agent
        self._approvals = approvals
        self._audit = audit
        self._auth = auth
        self._bodylog = bodylog
        self._history = history
        self._isolation = isolation
        self._presets = presets
        self._providers = providers
        self._attachments = attachments
        self._queue = queue

    async def on_finished(self, job: Job) -> None:
        """取り消しや時間切れを、受付の応答に反映する。"""
        adapter = self._adapters.get(job.msg.platform)
        if adapter is None or job.delivered:
            return
        message = (
            "時間切れのため、中断しました" if job.timed_out else _FINISHED_MESSAGES.get(job.status)
        )
        if message is not None:
            await deliver(adapter, job, f"タスク {job.id}: {message}")

    async def __call__(self, job: Job) -> None:
        adapter = self._adapters[job.msg.platform]
        try:
            await self._execute(adapter, job)
        except AttachmentError as e:
            await deliver(adapter, job, f"添付を受け付けられません: {e}")
        except LLMError as e:
            await deliver(adapter, job, f"タスク {job.id}: {e}")
            raise
        except Exception:
            await deliver(adapter, job, f"タスク {job.id}: 処理に失敗しました")
            raise

    async def _record_preset(self, job: Job, preset: Preset, reason: str) -> None:
        await self._audit.record(
            "llm_preset_used",
            principal=job.msg.principal,
            name=self._auth.name_of(job.msg.principal),
            platform=job.msg.platform,
            channel_id=job.msg.channel_id,
            task_id=job.id,
            status="success",
            plain={
                "preset": preset.name,
                "model": preset.model,
                "cloud": preset.cloud,
                "reason": reason,
            },
        )

    async def _approve_cloud(
        self,
        adapter: Adapter,
        job: Job,
        preset: Preset,
        context: ToolContext,
        attachments: list[LoadedAttachment],
    ) -> bool:
        """クラウドのタスクは、外部へ何も送る前に admin の承認を得る(4.6 節)。"""
        call = ToolCall(
            "llm",
            "llm.cloud_task",
            {
                "preset": preset.name,
                "model": preset.model,
                "prompt": job.msg.text.encode("utf-8", "replace").decode("utf-8"),
                "attachments": [a.filename for a in attachments],
            },
        )
        request = self._approvals.build_request(
            call, Level.L3, context, files=_approval_files(attachments)
        )
        result = await self._approvals.handle(adapter, context, request, slots=self._queue)
        approved = result.decision == "approved" and self._approvals.consume(
            request.approval_id,
            call,
            context=context,
            level=Level.L3,
            files=_approval_files(attachments),  # これから送る中身で照合する
        )
        if approved:
            await self._audit.record(
                "cloud_llm_approved",
                principal=job.msg.principal,
                name=self._auth.name_of(job.msg.principal),
                platform=job.msg.platform,
                channel_id=job.msg.channel_id,
                task_id=job.id,
                approver=result.approver,
                level=Level.L3,
                status="approved",
                plain={"preset": preset.name},
            )
        return approved

    async def _execute(self, adapter: Adapter, job: Job) -> None:
        msg = job.msg
        try:
            preset = self._presets.get(job.preset)
        except KeyError:
            await deliver(adapter, job, f"プリセット {job.preset} は設定にありません")
            return
        loaded = [await self._attachments.load(a) for a in msg.attachments]
        for item in loaded:
            await self._bodylog.write_attachment(
                job.id, item.filename, item.data, principal=msg.principal
            )
        has_images = any(a.image is not None for a in loaded)
        if has_images and not preset.vision:
            raise AttachmentError("このプリセットは画像を扱えません")

        context = ToolContext(
            job.id,
            msg.principal,
            msg.platform,
            msg.channel_id,
            msg.thread_id,
            cloud=preset.cloud,
            is_dm=msg.is_dm,
        )
        needs_approval = preset.cloud and self._presets.requires_cloud_approval
        if needs_approval and not await self._approve_cloud(adapter, job, preset, context, loaded):
            await deliver(
                adapter,
                job,
                f"タスク {job.id}: クラウド LLM の利用が承認されなかったため、実行しませんでした",
            )
            return

        async def on_fallback(fallback: Preset) -> None:
            await adapter.send(
                msg.channel_id,
                f"ローカルの LLM に失敗したため、クラウドのプリセット {fallback.name} に"
                "切り替えます(内容は外部に送られます)。",
                thread_id=msg.thread_id,
            )
            await self._record_preset(job, fallback, "fallback")

        llm = LLMSession(
            self._presets, self._providers, preset, has_images=has_images, on_fallback=on_fallback
        )
        key = history_key(self._isolation, msg)
        generation = self._history.generation(msg.principal)
        # 承認が必要なクラウドのタスクには、過去の会話を送らない(admin が内容を確認できないため)
        history = [] if needs_approval else await self._history.get(key)
        await self._record_preset(job, preset, "selected")
        answer = await self._agent.run(
            context=context,
            adapter=adapter,
            llm=llm,
            text=msg.text,
            history=history,
            attachments=loaded,
            slots=self._queue,
        )
        if job.stop_reason is not None:  # 取り消しを握りつぶされても、回答は送らない
            return
        answer = answer or "(応答がありませんでした)"
        await deliver(adapter, job, answer)
        job.delivered = True
        stored = msg.text
        if loaded:
            stored += f"\n[添付: {', '.join(a.filename for a in loaded)}]"
        await self._history.append(
            key, channel_id=msg.channel_id, user=stored, reply=answer, generation=generation
        )
