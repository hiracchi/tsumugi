"""PDF のテキスト抽出を、別プロセスで行う(壊れたファイルや展開爆弾で本体が止まらないように)。

`python -I -m tsumugi.core.pdf_worker <最大ページ数> <最大文字数>`。標準入力の PDF を読み、
テキストを標準出力に UTF-8 で書く。メモリと CPU 時間に上限をかける。
"""

from __future__ import annotations

import io
import resource
import sys

from pypdf import PdfReader

EXIT_BROKEN = 2
EXIT_ENCRYPTED = 3
EXIT_TOO_MANY_PAGES = 4
MEMORY_LIMIT_BYTES = 1024 * 1024 * 1024
CPU_LIMIT_SEC = 20


class PdfRefused(Exception):
    def __init__(self, code: int) -> None:
        super().__init__(code)
        self.code = code


def extract(data: bytes, max_pages: int, max_chars: int) -> str:
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        raise PdfRefused(EXIT_ENCRYPTED)
    if len(reader.pages) > max_pages:
        raise PdfRefused(EXIT_TOO_MANY_PAGES)
    parts: list[str] = []
    total = 0
    for page in reader.pages:
        text = page.extract_text()[: max_chars - total]
        parts.append(text)
        total += len(text)
        if total >= max_chars:
            break
    return "\n".join(parts)


def main(argv: list[str]) -> int:
    for kind, limit in ((resource.RLIMIT_AS, MEMORY_LIMIT_BYTES), (resource.RLIMIT_CPU,
                        CPU_LIMIT_SEC)):  # fmt: skip
        resource.setrlimit(kind, (limit, limit))
    try:
        text = extract(sys.stdin.buffer.read(), int(argv[0]), int(argv[1]))
    except PdfRefused as e:
        return e.code
    except Exception:
        return EXIT_BROKEN
    sys.stdout.buffer.write(text.encode("utf-8", "replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
