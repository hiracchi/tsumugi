"""LLM に提供するツール(MCP と内蔵)をまとめる。

実行関数は `ToolGate.run` に渡すためのもので、直接呼ばない(承認を通らない)。
"""

from __future__ import annotations

from tsumugi.core.audit import AuditLog
from tsumugi.core.gate import ToolExecutor
from tsumugi.core.llm.base import ToolSpec
from tsumugi.core.mcp_manager import MCPManager
from tsumugi.core.tools.fetch_guard import FETCH_SPEC, FetchTool
from tsumugi.core.tools.sysinfo import SYSINFO_SPEC, get_status
from tsumugi.core.types import PrincipalId, ToolCall, ToolContext, ToolResult


class Toolbox:
    def __init__(self, mcp: MCPManager, *, audit: AuditLog, fetch: FetchTool | None) -> None:
        self._mcp = mcp
        self._audit = audit
        self._fetch = fetch  # None: 設定に fetch がない

    async def list_tools(self, principal: PrincipalId) -> list[ToolSpec]:
        builtin = [SYSINFO_SPEC] if self._fetch is None else [SYSINFO_SPEC, FETCH_SPEC]
        return builtin + await self._mcp.list_tools(principal)

    def executor(self, context: ToolContext) -> ToolExecutor:
        async def on_redirect(url: str) -> None:
            # 追ったリダイレクト先も、監査ログに平文で残す
            await self._audit.record(
                "tool_call",
                principal=context.requester,
                platform=context.platform,
                channel_id=context.channel_id,
                task_id=context.task_id,
                tool="fetch.fetch",
                status="redirected",
                plain={"url": url[:4096]},
            )

        async def execute(call: ToolCall) -> ToolResult:
            if call.name == SYSINFO_SPEC.name:
                return await get_status()
            if call.name == FETCH_SPEC.name:
                if self._fetch is None:
                    return ToolResult("fetch は設定されていません", is_error=True)
                return await self._fetch.fetch(call.arguments, on_redirect=on_redirect)
            return await self._mcp.call(context.requester, call)

        return execute
