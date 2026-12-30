"""Claude Code のフックから呼ぶ小さなスクリプト(標準ライブラリだけ。`python -I` で実行する)。

引数は、セッションごとの鍵のファイルと、書き出し先のディレクトリ。標準入力のフックの内容から
必要な項目だけを取り出し、鍵で HMAC を付けて、ファイルを原子的に置く。何も出力せず、常に 0 で
終わる(フックが、エージェントの確認や動作を変えないように)。指示の本文は、ハッシュだけを渡す。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Mapping

MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_MESSAGE_CHARS = 200_000
MAX_TRANSCRIPT_PATH_CHARS = 4096
_KEPT = (
    "hook_event_name",
    "session_id",
    "permission_mode",
    "tool_name",
    "tool_use_id",
    "notification_type",
    "reason",
)
# Claude Code が長めの貼り付けを受け取るときの包み。全体が 1 組で、id が一致するものだけ
_WRAPPED_RE = re.compile(
    r'[\r\n]*<pasted_content id="([A-Za-z0-9_-]{1,64})">(?:\r\n|\r|\n)'
    r"(.*?)"  # 短い方から合わせて、CRLF を 1 つの改行として包みの側に入れる
    r'(?:\r\n|\r|\n)</pasted_content id="\1">[\r\n]*',
    re.DOTALL,
)
_WRAP_TAGS = ("<pasted_content id=", "</pasted_content id=")


def unwrap_pasted(text: str) -> str | None:
    """全体がちょうど 1 組の包みなら、その中身。そうでなければ None。"""
    match = _WRAPPED_RE.fullmatch(text)
    if match is None or any(tag in match[2] for tag in _WRAP_TAGS):
        return None
    return match[2]


def prompt_digest(text: str) -> str:
    """送った指示と、エージェントが受け取った指示を比べるためのハッシュ。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8", "replace")).hexdigest()


def input_digest(tool_input: Mapping[str, object]) -> str:
    """ツールの入力を比べるためのハッシュ(フックの記録どうしの対応に使う)。"""
    cleaned = {k: v for k, v in tool_input.items() if v is not False and v is not None and v != ""}
    dumped = json.dumps(cleaned, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(dumped.encode("utf-8", "replace")).hexdigest()


def build_record(data: dict[str, object]) -> dict[str, object]:
    record: dict[str, object] = {k: data[k] for k in _KEPT if isinstance(data.get(k), str)}
    message = data.get("last_assistant_message")
    if isinstance(message, str):
        record["message"] = message[:MAX_MESSAGE_CHARS]
    prompt = data.get("prompt")
    if isinstance(prompt, str):
        record["prompt_digest"] = prompt_digest(prompt)
        inner = unwrap_pasted(prompt)
        if inner is not None:
            record["unwrapped_digest"] = prompt_digest(inner)
    tool_input = data.get("tool_input")
    if isinstance(tool_input, dict):
        record["input_digest"] = input_digest(tool_input)
    transcript_path = data.get("transcript_path")
    if (
        isinstance(transcript_path, str)
        and 0 < len(transcript_path) <= MAX_TRANSCRIPT_PATH_CHARS
        and "\x00" not in transcript_path
    ):
        record["transcript_path"] = transcript_path
    return record


def write_record(key: bytes, spool: str, record: dict[str, object]) -> None:
    payload = json.dumps(record, ensure_ascii=True, separators=(",", ":"))
    mac = hmac.new(key, payload.encode("ascii"), hashlib.sha256).hexdigest()
    handle, temporary = tempfile.mkstemp(dir=spool, prefix=".new-")
    with os.fdopen(handle, "w", encoding="ascii") as out:
        out.write(json.dumps({"p": payload, "m": mac}))
    os.rename(temporary, os.path.join(spool, f"{time.time_ns():020d}-{os.getpid()}.json"))


def main(argv: list[str]) -> int:
    try:
        key_file, spool = argv
        with open(key_file, "rb") as handle:
            key = handle.read(64)
        data = json.loads(sys.stdin.buffer.read(MAX_INPUT_BYTES))
        if isinstance(data, dict):
            write_record(key, spool, build_record(data))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
