"""テスト用の最小の MCP サーバー(stdio、JSON-RPC)。`env` ツールは、自分の環境変数名を返す。"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any


def main() -> None:
    grandchild = 0
    if "--grandchild" in sys.argv:
        # 親が終了しても残る子(MCP サーバーが起動する補助プロセスの模擬)
        grandchild = subprocess.Popen(
            ["sleep", "60"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).pid
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        method, params = request.get("method"), request.get("params") or {}
        response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        if method == "initialize":
            response["result"] = {
                "protocolVersion": params["protocolVersion"],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
        elif method == "tools/list":
            response["result"] = {"tools": [{"name": "env", "inputSchema": {"type": "object"}}]}
        elif method == "tools/call":
            if params["arguments"].get("exit"):
                return
            text = json.dumps(
                {"env": sorted(os.environ), "cwd": os.getcwd(), "grandchild": grandchild}
            )
            response["result"] = {"content": [{"type": "text", "text": text}]}
        else:
            response["error"] = {"code": -32601, "message": "not found"}
        sys.stdout.write(json.dumps(response) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
