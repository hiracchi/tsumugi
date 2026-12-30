"""FakeBackend: AgentBackend を満たすメモリ上の偽実装。"""

from __future__ import annotations

from collections import deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

from tsumugi.core.hub.backend import (
    BackendError,
    BackendEvent,
    Capabilities,
    PendingPrompt,
    PromptNotOpenError,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
    WorkState,
)

DEFAULT_CAPABILITIES = Capabilities(
    approval="relay",
    question=True,
    interrupt=True,
    stop=True,
    resume=True,
    log=True,
    event_stream=True,
)

_VALID_OPS = frozenset(
    {
        "capabilities",
        "start",
        "send",
        "answer",
        "decide",
        "interrupt",
        "stop",
        "resume",
        "status",
        "events",
        "read_log",
    }
)


@dataclass(frozen=True)
class BackendCall:
    """FakeBackend に対して呼ばれた操作の記録。"""

    op: str
    args: dict[str, Any]


@dataclass
class _Session:
    ref: SessionRef
    workspace_key: str
    agent: str | None
    instruction: str
    initial_event: BackendEvent
    events: list[BackendEvent] = field(default_factory=list)
    open_prompts: dict[str, PendingPrompt] = field(default_factory=dict)
    log: str = ""


class FakeBackend:
    """外部プロセスや通信を使わずメモリ上で動く AgentBackend の偽物。"""

    def __init__(
        self,
        name: str = "fake",
        capabilities: Capabilities = DEFAULT_CAPABILITIES,
    ) -> None:
        self.name: str = name
        self._capabilities = capabilities
        self.calls: list[BackendCall] = []
        self.sent: list[tuple[SessionRef, str]] = []
        self.answers: list[tuple[SessionRef, str, str]] = []
        self.decisions: list[tuple[SessionRef, str, bool]] = []
        self.interrupted: list[SessionRef] = []
        self.stopped: list[SessionRef] = []
        self.resumed: list[tuple[SessionRef, SessionRef]] = []

        self._sessions: dict[str, _Session] = {}
        self._next_session_num = 0
        self._next_cursor_num = 0
        # 操作の種類ごとに独立した request_id 空間を持つ
        self._start_requests: dict[str, SessionRef] = {}
        self._send_requests: set[str] = set()
        self._resume_requests: dict[str, SessionRef] = {}
        self._failures: dict[str, deque[BaseException]] = {}

    def _record(self, op: str, **args: Any) -> None:
        self.calls.append(BackendCall(op, args))
        queue = self._failures.get(op)
        if queue:
            raise queue.popleft()

    def _alloc_cursor(self) -> str:
        self._next_cursor_num += 1
        return f"{self._next_cursor_num:08d}"

    def _alloc_session_ref(self) -> SessionRef:
        self._next_session_num += 1
        return SessionRef(self.name, f"session-{self._next_session_num}")

    def _get_session(self, ref: SessionRef) -> _Session:
        if ref.backend != self.name:
            raise UnknownSessionError(
                f"バックエンド名が一致しません: expected={self.name!r}, got={ref.backend!r}"
            )
        session = self._sessions.get(ref.external_id)
        if session is None:
            raise UnknownSessionError(f"未知のセッションです: {ref.external_id!r}")
        return session

    def _require_supported(self, supported: bool, op: str) -> None:
        if not supported:
            raise UnsupportedOperationError(f"このバックエンドは {op} に対応していません")

    def called_ops(self) -> list[str]:
        """呼ばれた操作名を順番に返す。"""
        return [c.op for c in self.calls]

    def add_event(
        self,
        ref: SessionRef,
        state: WorkState,
        *,
        message: str | None = None,
        prompt: PendingPrompt | None = None,
        note: Literal["rejected"] | None = None,
    ) -> BackendEvent:
        """テスト用: セッションに出来事を追加し、発行した BackendEvent を返す。"""
        session = self._get_session(ref)
        event = BackendEvent(
            cursor=self._alloc_cursor(),
            state=state,
            message=message,
            prompt=prompt,
            note=note,
        )
        session.events.append(event)
        if prompt is not None:
            session.open_prompts[prompt.prompt_id] = prompt
        return event

    def append_log(self, ref: SessionRef, text: str) -> None:
        """テスト用: セッションのログ末尾に文字列を追加する。"""
        session = self._get_session(ref)
        session.log += text

    def fail_next(self, op: str, exc: BaseException) -> None:
        """テスト用: 指定した操作の次の呼び出しで例外を送出させる。"""
        if op not in _VALID_OPS:
            raise ValueError(f"未知の操作名です: {op!r}")
        self._failures.setdefault(op, deque()).append(exc)

    def forget(self, ref: SessionRef) -> None:
        """テスト用: セッションを外部から消す。"""
        self._get_session(ref)
        del self._sessions[ref.external_id]
        self._start_requests = {k: v for k, v in self._start_requests.items() if v != ref}
        self._resume_requests = {k: v for k, v in self._resume_requests.items() if v != ref}

    async def capabilities(self) -> Capabilities:
        self._record("capabilities")
        return self._capabilities

    async def start(
        self,
        *,
        workspace_key: str,
        agent: str | None,
        instruction: str,
        request_id: str,
    ) -> SessionRef:
        self._record(
            "start",
            workspace_key=workspace_key,
            agent=agent,
            instruction=instruction,
            request_id=request_id,
        )
        existing = self._start_requests.get(request_id)
        if existing is not None:
            return existing
        ref = self._alloc_session_ref()
        initial = BackendEvent(cursor=self._alloc_cursor(), state="starting")
        self._sessions[ref.external_id] = _Session(
            ref=ref,
            workspace_key=workspace_key,
            agent=agent,
            instruction=instruction,
            initial_event=initial,
        )
        self._start_requests[request_id] = ref
        return ref

    async def send(self, ref: SessionRef, text: str, *, request_id: str) -> None:
        self._record("send", ref=ref, text=text, request_id=request_id)
        self._get_session(ref)
        if request_id in self._send_requests:
            return
        self._send_requests.add(request_id)
        self.sent.append((ref, text))

    async def answer(self, ref: SessionRef, prompt_id: str, text: str) -> None:
        self._record("answer", ref=ref, prompt_id=prompt_id, text=text)
        self._require_supported(self._capabilities.question, "answer")
        session = self._get_session(ref)
        prompt = session.open_prompts.get(prompt_id)
        if prompt is None or prompt.kind != "question":
            raise PromptNotOpenError(f"開いている質問プロンプトがありません: {prompt_id!r}")
        del session.open_prompts[prompt_id]
        self.answers.append((ref, prompt_id, text))

    async def decide(self, ref: SessionRef, prompt_id: str, *, allow: bool) -> None:
        self._record("decide", ref=ref, prompt_id=prompt_id, allow=allow)
        self._require_supported(
            self._capabilities.approval in ("relay", "deny_only"),
            "decide",
        )
        session = self._get_session(ref)
        if self._capabilities.approval == "deny_only" and allow:
            raise BackendError("approval='deny_only' のバックエンドでは許可(allow=True)できません")
        prompt = session.open_prompts.get(prompt_id)
        if prompt is None or prompt.kind != "approval":
            raise PromptNotOpenError(f"開いている承認プロンプトがありません: {prompt_id!r}")
        del session.open_prompts[prompt_id]
        self.decisions.append((ref, prompt_id, allow))

    async def interrupt(self, ref: SessionRef) -> None:
        self._record("interrupt", ref=ref)
        self._require_supported(self._capabilities.interrupt, "interrupt")
        self._get_session(ref)
        self.interrupted.append(ref)

    async def stop(self, ref: SessionRef) -> None:
        self._record("stop", ref=ref)
        self._require_supported(self._capabilities.stop, "stop")
        self._get_session(ref)
        self.stopped.append(ref)

    async def resume(self, ref: SessionRef, *, request_id: str) -> SessionRef:
        self._record("resume", ref=ref, request_id=request_id)
        self._require_supported(self._capabilities.resume, "resume")
        old_session = self._get_session(ref)
        existing = self._resume_requests.get(request_id)
        if existing is not None:
            return existing
        new_ref = self._alloc_session_ref()
        initial = BackendEvent(cursor=self._alloc_cursor(), state="starting")
        self._sessions[new_ref.external_id] = _Session(
            ref=new_ref,
            workspace_key=old_session.workspace_key,
            agent=old_session.agent,
            instruction=old_session.instruction,
            initial_event=initial,
            log=old_session.log,
        )
        self._resume_requests[request_id] = new_ref
        self.resumed.append((ref, new_ref))
        return new_ref

    async def status(self, ref: SessionRef) -> BackendEvent:
        self._record("status", ref=ref)
        session = self._get_session(ref)
        if session.events:
            return session.events[-1]
        return session.initial_event

    async def events(
        self,
        ref: SessionRef,
        *,
        after: str | None,
    ) -> AsyncIterator[BackendEvent]:
        self._record("events", ref=ref, after=after)
        self._require_supported(self._capabilities.event_stream, "events")
        session = self._get_session(ref)
        start_idx = 0
        if after is not None and after != session.initial_event.cursor:
            idx = next(
                (i for i, ev in enumerate(session.events) if ev.cursor == after),
                None,
            )
            if idx is None:
                raise BackendError(f"未知の cursor です: {after!r}")
            start_idx = idx + 1
        snapshot = list(session.events[start_idx:])
        for event in snapshot:
            yield event

    async def read_log(self, ref: SessionRef, *, limit: int) -> str:
        self._record("read_log", ref=ref, limit=limit)
        self._require_supported(self._capabilities.log, "read_log")
        session = self._get_session(ref)
        if limit <= 0:
            return ""
        return session.log[-limit:]
