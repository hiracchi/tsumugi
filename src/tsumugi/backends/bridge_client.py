"""BridgeBackend: ブリッジの Unix ソケットを使う `AgentBackend`(bot 側)。

失敗は、送信のどの時点で切れたかで分ける。自動で再送はしない。

- 接続できない: 何も送っていないので `BackendOfflineError`。
- 送り始めた後の失敗(切断、時間切れ、壊れた応答): 届いたか分からないので `OutcomeUnknownError`。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ValidationError

from tsumugi.backends import wire
from tsumugi.core.hub.backend import (
    BackendError,
    BackendEvent,
    BackendOfflineError,
    Capabilities,
    OutcomeUnknownError,
    PendingPrompt,
    PromptNotOpenError,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
)

logger = logging.getLogger(__name__)

# `SessionManager` の時間切れ(30 秒)より先に、こちらで分類する
_TIMEOUT_SEC = 28.0
_CONNECT_TIMEOUT_SEC = 5.0

_ERRORS: dict[str, type[BackendError]] = {
    "unsupported_operation": UnsupportedOperationError,
    "unknown_session": UnknownSessionError,
    "prompt_not_open": PromptNotOpenError,
    "outcome_unknown": OutcomeUnknownError,
    # どれも「実行していない」失敗
    "offline": BackendOfflineError,
    "unauthorized": BackendOfflineError,
    "busy": BackendOfflineError,
    "backend_error": BackendError,
    "rate_limited": BackendError,
    "bad_request": BackendError,
    "unknown_workspace": BackendError,
    "session_limit": BackendError,
}


class BridgeBackend:
    def __init__(
        self,
        socket_path: Path,
        token: str,
        *,
        name: str = wire.BACKEND_NAME,
        timeout_sec: float = _TIMEOUT_SEC,
    ) -> None:
        self.name = name
        self._path = socket_path
        self._token = token
        self._timeout = timeout_sec

    async def _exchange(self, payload: bytes) -> bytes:
        try:
            async with asyncio.timeout(min(_CONNECT_TIMEOUT_SEC, self._timeout)):
                reader, writer = await asyncio.open_unix_connection(
                    self._path, limit=wire.MAX_RESPONSE_BYTES
                )
        except (OSError, TimeoutError) as e:
            raise BackendOfflineError(f"ブリッジに接続できません({type(e).__name__})") from None
        try:
            async with asyncio.timeout(self._timeout):
                writer.write(payload)
                await writer.drain()
                line = await reader.readline()
        except (OSError, TimeoutError, ValueError) as e:
            # ValueError は、応答が上限より長いとき
            raise OutcomeUnknownError(
                f"ブリッジの応答を受け取れません({type(e).__name__})"
            ) from None
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
        if not line.endswith(b"\n"):
            raise OutcomeUnknownError("ブリッジの応答が途中で切れました")
        return line

    async def _call(self, op: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = wire.encode(
                {"v": wire.VERSION, "token": self._token, "op": op, "params": params}
            )
        except ValueError, TypeError:
            raise BackendError("要求を作れません") from None
        if len(payload) > wire.MAX_REQUEST_BYTES:
            raise BackendError("要求が大きすぎます")
        line = await self._exchange(payload)
        try:
            response = wire.decode(line)
            if response.get("ok") is True and isinstance(response.get("result"), dict):
                result: dict[str, Any] = response["result"]
                return result
            error = wire.ErrorModel.model_validate(response["error"])
        except ValueError, KeyError, ValidationError:
            raise OutcomeUnknownError("ブリッジの応答を読めません") from None
        # ブリッジの文は使わない(コードと理由コードだけで分ける)
        raise _ERRORS[error.code](f"ブリッジが断りました({error.code})", reason=error.reason)

    @staticmethod
    def _parse[M: BaseModel](model: type[M], result: dict[str, Any]) -> M:
        try:
            return model.model_validate(result)
        except ValidationError:
            raise OutcomeUnknownError("ブリッジの応答の形式が違います") from None

    def _external(self, ref: SessionRef) -> str:
        if ref.backend != self.name:
            raise UnknownSessionError("ほかの接続先のセッションです")
        return ref.external_id

    @staticmethod
    def _event(model: wire.EventModel) -> BackendEvent:
        prompt = model.prompt
        return BackendEvent(
            cursor=model.cursor,
            state=model.state,
            message=model.message,
            prompt=None
            if prompt is None
            else PendingPrompt(
                prompt.prompt_id,
                prompt.kind,
                prompt.text,
                tuple(prompt.choices),
                prompt.complete,
            ),
            note=model.note,
        )

    # ---- AgentBackend ----

    async def capabilities(self) -> Capabilities:
        model = self._parse(wire.CapabilitiesModel, await self._call("capabilities", {}))
        return Capabilities(**model.model_dump())

    async def start(
        self, *, workspace_key: str, agent: str | None, instruction: str, request_id: str
    ) -> SessionRef:
        result = await self._call(
            "start",
            {
                "workspace_key": workspace_key,
                "agent": agent,
                "instruction": instruction,
                "request_id": request_id,
            },
        )
        return SessionRef(self.name, self._parse(wire.RefModel, result).external_id)

    async def send(self, ref: SessionRef, text: str, *, request_id: str) -> None:
        await self._call(
            "send", {"external_id": self._external(ref), "text": text, "request_id": request_id}
        )

    async def answer(self, ref: SessionRef, prompt_id: str, text: str) -> None:
        await self._call(
            "answer", {"external_id": self._external(ref), "prompt_id": prompt_id, "text": text}
        )

    async def decide(self, ref: SessionRef, prompt_id: str, *, allow: bool) -> None:
        await self._call(
            "decide", {"external_id": self._external(ref), "prompt_id": prompt_id, "allow": allow}
        )

    async def interrupt(self, ref: SessionRef) -> None:
        await self._call("interrupt", {"external_id": self._external(ref)})

    async def stop(self, ref: SessionRef) -> None:
        await self._call("stop", {"external_id": self._external(ref)})

    async def resume(self, ref: SessionRef, *, request_id: str) -> SessionRef:
        result = await self._call(
            "resume", {"external_id": self._external(ref), "request_id": request_id}
        )
        return SessionRef(self.name, self._parse(wire.RefModel, result).external_id)

    async def status(self, ref: SessionRef) -> BackendEvent:
        result = await self._call("status", {"external_id": self._external(ref)})
        return self._event(self._parse(wire.EventModel, result))

    async def events(self, ref: SessionRef, *, after: str | None) -> AsyncIterator[BackendEvent]:
        result = await self._call("events", {"external_id": self._external(ref), "after": after})
        for model in self._parse(wire.EventsModel, result).events:
            yield self._event(model)

    async def read_log(self, ref: SessionRef, *, limit: int) -> str:
        result = await self._call(
            "read_log",
            {
                "external_id": self._external(ref),
                "limit": max(0, min(limit, wire.MAX_LOG_CHARS)),
            },
        )
        return self._parse(wire.LogModel, result).text
