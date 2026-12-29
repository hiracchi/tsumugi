"""Orca の CLI の呼び出し。シェルを通さず、引数の列で呼ぶ。出力は信用せず、形式を確かめる。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

# 実機で確かめた版。ほかの版では、起動時に警告する
TESTED_VERSIONS = frozenset({"1.4.323"})
_TIMEOUT_SEC = 8.0
_MAX_OUTPUT_BYTES = 2 * 1024 * 1024
HANDLE_RE = re.compile(r"term_[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


class OrcaError(Exception):
    """CLI が失敗を返した(実行されていない)。`code` は Orca のエラーコード。"""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class OrcaUnavailableError(OrcaError):
    """CLI を起動できなかった(何も送っていない)。"""


class OrcaUnclearError(OrcaError):
    """時間切れや、読めない応答。実行されたかは分からない。"""


Runner = Callable[[list[str]], Awaitable[dict[str, Any]]]


def child_environment() -> dict[str, str]:
    """CLI に渡す環境変数。ブリッジのトークンや、Orca の端末の変数は渡さない。"""
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8"}
    for name in ("HOME", "XDG_RUNTIME_DIR"):
        if value := os.environ.get(name):
            env[name] = value
    return env


class OrcaCli:
    def __init__(self, executable: Path, *, timeout_sec: float = _TIMEOUT_SEC) -> None:
        self._executable = executable
        self._timeout = timeout_sec

    async def _exec(self, args: list[str]) -> bytes:
        try:
            process = await asyncio.create_subprocess_exec(
                os.fspath(self._executable),
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=child_environment(),
                cwd="/",
            )
        except OSError as e:
            raise OrcaUnavailableError(type(e).__name__) from None
        stdout = process.stdout
        assert stdout is not None
        output = bytearray()
        try:
            async with asyncio.timeout(self._timeout):
                while chunk := await stdout.read(65536):
                    output += chunk
                    if len(output) > _MAX_OUTPUT_BYTES:
                        raise OrcaUnclearError("too_large")
                await process.wait()
        except TimeoutError:
            raise OrcaUnclearError("timeout") from None
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                # 残りを読み捨てないと、パイプが詰まって終了を待てない
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(self._timeout):
                        while await stdout.read(65536):
                            pass
                        await process.wait()
        return bytes(output)

    async def version(self) -> str:
        return (await self._exec(["--version"])).decode("utf-8", "replace").strip()[:40]

    async def __call__(self, args: list[str]) -> dict[str, Any]:
        output = await self._exec([*args, "--json"])
        try:
            data = json.loads(output)
            if data["ok"] is True and isinstance(data["result"], dict):
                result: dict[str, Any] = data["result"]
                return result
            code = data["error"]["code"]
        except ValueError, KeyError, TypeError, RecursionError:
            raise OrcaUnclearError("bad_output") from None
        if data["ok"] is False and isinstance(code, str):
            raise OrcaError(code[:64])
        raise OrcaUnclearError("bad_output")
