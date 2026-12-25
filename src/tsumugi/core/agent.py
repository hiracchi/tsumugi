"""AgentLoop: LLM を呼び、ツール呼び出しを解決しながら最終回答を得る(docs/DESIGN.md 2.4 節)。

ツールは、必ず `ToolGate.run` を通して実行する。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from tsumugi.core.approval import ApprovalChannel, TaskSlots
from tsumugi.core.attachments import LoadedAttachment
from tsumugi.core.bodylog import BodyLog
from tsumugi.core.gate import ToolGate
from tsumugi.core.llm.base import LLMMessage, ToolSpec
from tsumugi.core.llm.presets import LLMSession
from tsumugi.core.prompts import Prompts
from tsumugi.core.tools import Toolbox
from tsumugi.core.types import ToolCall, ToolContext

MAX_CALLS_PER_REPLY = 8
MAX_TOOL_RESULT_CHARS = 20_000
MAX_DESCRIPTION_CHARS = 1024


def wire_name(name: str) -> str:
    """LLM の API は、ツール名に `.` を使えない。"""
    return name.replace(".", "__")


class AgentLoop:
    def __init__(
        self,
        *,
        gate: ToolGate,
        toolbox: Toolbox,
        bodylog: BodyLog,
        prompts: Prompts,
        max_iterations: int = 10,
    ) -> None:
        self._gate = gate
        self._toolbox = toolbox
        self._bodylog = bodylog
        self._prompts = prompts
        self._max_iterations = max_iterations

    async def run(
        self,
        *,
        context: ToolContext,
        adapter: ApprovalChannel,
        llm: LLMSession,
        text: str,
        history: Sequence[tuple[str, str]] = (),
        attachments: Sequence[LoadedAttachment] = (),
        slots: TaskSlots | None = None,
    ) -> str:
        specs = await self._toolbox.list_tools(context.requester)
        names = {wire_name(s.name): s.name for s in specs}
        available = frozenset(names.values())
        tools = [
            ToolSpec(wire_name(s.name), s.description[:MAX_DESCRIPTION_CHARS], s.parameters)
            for s in specs
        ]
        tag = self._prompts.new_tag()
        content = [text]
        content += [
            Prompts.wrap(tag, f"添付ファイル: {a.filename}", a.text)
            for a in attachments
            if a.text is not None
        ]
        messages = [LLMMessage("system", self._prompts.system(tag))]
        messages += [
            LLMMessage("assistant" if role == "assistant" else "user", body)
            for role, body in history
        ]
        messages.append(
            LLMMessage(
                "user",
                "\n\n".join(content),
                images=tuple(a.image for a in attachments if a.image is not None),
            )
        )

        tools_ran = False
        for _ in range(self._max_iterations):
            # ツールを動かした後は、切り替えない(ローカルで得た結果を、外部へ送らないように)
            reply = await llm.chat(messages, tools, may_fallback=not tools_ran)
            if reply.text:
                await self._bodylog.write(
                    context.task_id, "reply", reply.text, principal=context.requester
                )
            if not reply.tool_calls:
                return reply.text
            messages.append(
                LLMMessage("assistant", reply.text, tool_calls=reply.tool_calls, raw=reply.raw)
            )
            for index, requested in enumerate(reply.tool_calls):
                name = names.get(requested.name, requested.name)
                call = ToolCall(name.partition(".")[0], name, requested.arguments)
                current = replace(context, cloud=llm.cloud)
                if index < MAX_CALLS_PER_REPLY:
                    outcome = await self._gate.run(
                        call,
                        current,
                        adapter,
                        self._toolbox.executor(current),
                        slots=slots,
                        available=available,
                    )
                    tools_ran = True
                    result = outcome.result.content
                    if len(result) > MAX_TOOL_RESULT_CHARS:
                        result = result[:MAX_TOOL_RESULT_CHARS] + "\n…(長いため、以降を省略)"
                else:
                    await self._gate.skip(call, current, "1 回の応答の呼び出しの上限")
                    result = "1 回の応答で呼べるツールの上限を超えたため、実行しませんでした"
                messages.append(
                    LLMMessage(
                        "tool",
                        Prompts.wrap(tag, "ツールの結果", result),
                        tool_call_id=requested.id,
                        name=requested.name,
                    )
                )
        return f"ツール呼び出しの反復が上限({self._max_iterations} 回)に達したため、中断しました。"
