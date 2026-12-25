"""MCP サーバーの監督プロセス。サーバーが終了したら、プロセスグループごと止める。

`python -I -m tsumugi.core.mcp_supervisor <pid ファイル> <コマンド> [引数...]`。標準入出力は
そのままサーバーに引き継ぐ。MCP SDK は、このプロセスを新しいプロセスグループで起動するので、
サーバーが起動した子孫(`npx` の下の node など)も、同じグループに残る限り後に残らない。
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
from pathlib import Path

EXIT_NOT_STARTED = 127


def main(argv: list[str]) -> int:
    pid_file, command = Path(argv[0]), argv[1:]
    # グループへの SIGTERM では先に終わらず、サーバーの終了を見届ける。SIG_IGN ではなく
    # ハンドラーにするのは、起動するサーバーに引き継がれないようにするため
    signal.signal(signal.SIGTERM, lambda signum, frame: None)
    pid_file.write_text(str(os.getpid()), encoding="ascii")
    try:
        server = subprocess.Popen(command)
    except OSError:
        return EXIT_NOT_STARTED
    # パイプはサーバーだけが持つ(サーバーが閉じたら、親に EOF が届く)
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.dup2(null, 1)
    code = server.wait()
    if os.getpgrp() == os.getpid():  # 自分がグループの先頭のときだけ(親を巻き込まない)
        os.killpg(0, signal.SIGKILL)  # 自分も含めて終了する
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
