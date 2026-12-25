"""内蔵の sysinfo ツール: CPU、メモリ、GPU の状態(読み取りだけ。引数なし)。"""

from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

from tsumugi.core.llm.base import ToolSpec
from tsumugi.core.types import ToolResult

SYSINFO_SPEC = ToolSpec(
    "sysinfo.get_status",
    "このサーバーの CPU、メモリ、GPU の状態を取得する。",
    {"type": "object", "properties": {}},
)

_GPU_QUERY = "name,utilization.gpu,memory.used,memory.total,temperature.gpu"
_TIMEOUT_SEC = 10


def _memory(meminfo: Path) -> str:
    try:
        values = {
            key: int(rest.split()[0])
            for key, _, rest in (
                line.partition(":") for line in meminfo.read_text(encoding="ascii").splitlines()
            )
            if rest.split()
        }
        total, available = values["MemTotal"], values["MemAvailable"]
    except (OSError, ValueError, KeyError):
        return "メモリ: 取得できません"
    return f"メモリ: 使用 {(total - available) / 1048576:.1f} GiB / {total / 1048576:.1f} GiB"


async def _gpu(command: str | None) -> str:
    if command is None:
        return "GPU: nvidia-smi がありません"
    try:
        process = await asyncio.create_subprocess_exec(
            command,
            f"--query-gpu={_GPU_QUERY}",
            "--format=csv,noheader",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env={"PATH": os.defpath},
        )
    except OSError:
        return "GPU: 取得できません"
    try:
        async with asyncio.timeout(_TIMEOUT_SEC):
            out, _ = await process.communicate()
    except TimeoutError:
        return "GPU: 時間内に取得できません"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        return "GPU: 取得できません"
    return f"GPU({_GPU_QUERY}):\n{out.decode('utf-8', 'replace').strip()[:4000]}"


async def get_status(
    *, meminfo: Path = Path("/proc/meminfo"), nvidia_smi: str | None = None
) -> ToolResult:
    command = nvidia_smi or shutil.which("nvidia-smi")
    load = ", ".join(f"{v:.2f}" for v in os.getloadavg())
    lines = [
        f"CPU: {os.cpu_count()} コア、負荷平均(1、5、15 分)= {load}",
        _memory(meminfo),
        await _gpu(command),
    ]
    return ToolResult("\n".join(lines))
