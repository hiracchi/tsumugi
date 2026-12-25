"""添付の取り込み: テキスト系、PDF、画像(docs/DESIGN.md 3.2 節、4.7 節)。

サイズ、拡張子、件数、展開後の文字数・ページ数・画素数に上限がある。壊れたファイルや
想定外の内容は `AttachmentError`(利用者に見せる理由)にする。
"""

from __future__ import annotations

import asyncio
import sys
import unicodedata
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Literal

from tsumugi.config.models import AttachmentsConfig
from tsumugi.core import pdf_worker
from tsumugi.core.llm.base import ImagePart
from tsumugi.core.types import Attachment

TEXT_EXTENSIONS = frozenset(
    {".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg",
     ".xml", ".html", ".tex", ".rst", ".py", ".sh", ".js", ".ts", ".c", ".h", ".cpp", ".hpp",
     ".rs", ".go", ".java", ".f90", ".r", ".jl", ".sql"}
)  # fmt: skip
IMAGE_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}
MAX_FILES = 5
MAX_FILE_CHARS = 50_000  # 1 ファイルから LLM に渡す文字数
MAX_PDF_PAGES = 100
MAX_IMAGE_PIXELS = 40_000_000
PDF_TIMEOUT_SEC = 30.0


class AttachmentError(Exception):
    """添付を受け付けられない理由(利用者に見せる)。"""


@dataclass(frozen=True)
class LoadedAttachment:
    filename: str
    kind: Literal["text", "pdf", "image"]
    data: bytes = field(repr=False)
    text: str | None = None
    image: ImagePart | None = None


def safe_filename(filename: str) -> str:
    """表示と記録に使う名前(パスとしては使わない)。"""
    name = PurePosixPath(filename.replace("\\", "/")).name
    name = "".join(c for c in name if not unicodedata.category(c).startswith("C"))
    return name[-128:] or "file"


def _extension(filename: str) -> str:
    return PurePosixPath(safe_filename(filename)).suffix.lower()


def is_image(filename: str) -> bool:
    return _extension(filename) in IMAGE_TYPES


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    i = 2
    while i + 9 <= len(data):
        if data[i] != 0xFF:
            return None
        marker = data[i + 1]
        if marker == 0xFF:  # 詰め物
            i += 1
            continue
        if marker == 0x01 or 0xD0 <= marker <= 0xD9:  # 長さのないマーカー
            i += 2
            continue
        length = int.from_bytes(data[i + 2 : i + 4])
        if length < 2:
            return None
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            return int.from_bytes(data[i + 7 : i + 9]), int.from_bytes(data[i + 5 : i + 7])
        i += 2 + length
    return None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    chunk = data[12:16]
    if len(data) < 30:
        return None
    if chunk == b"VP8X":
        return (
            1 + int.from_bytes(data[24:27], "little"),
            1 + int.from_bytes(data[27:30], "little"),
        )
    if chunk == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
        return (
            int.from_bytes(data[26:28], "little") & 0x3FFF,
            int.from_bytes(data[28:30], "little") & 0x3FFF,
        )
    if chunk == b"VP8L" and data[20] == 0x2F:
        bits = int.from_bytes(data[21:25], "little")
        return 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
    return None


def image_size(mime: str, data: bytes) -> tuple[int, int] | None:
    """ヘッダーから (幅, 高さ) を読む。形式が合わなければ None。"""
    if mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR":
        if len(data) < 24:
            return None
        return int.from_bytes(data[16:20]), int.from_bytes(data[20:24])
    if mime == "image/gif" and data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if mime == "image/jpeg" and data.startswith(b"\xff\xd8"):
        return _jpeg_size(data)
    if mime == "image/webp" and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return _webp_size(data)
    return None


def _decode_text(data: bytes) -> str:
    if b"\x00" in data:
        raise AttachmentError("テキストではないファイルです")
    for encoding in ("utf-8-sig", "cp932"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise AttachmentError("文字コードを判定できません(UTF-8 にしてください)")


_PDF_ERRORS = {
    pdf_worker.EXIT_ENCRYPTED: "暗号化された PDF は読めません",
    pdf_worker.EXIT_TOO_MANY_PAGES: f"PDF は {MAX_PDF_PAGES} ページまでです",
}


async def extract_pdf(data: bytes, *, timeout_sec: float = PDF_TIMEOUT_SEC) -> str:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        pdf_worker.__name__,
        str(MAX_PDF_PAGES),
        str(MAX_FILE_CHARS),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env={},
    )
    try:
        async with asyncio.timeout(timeout_sec):
            out, _ = await process.communicate(data)
    except TimeoutError:
        raise AttachmentError("PDF の読み取りが時間切れになりました") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        message = _PDF_ERRORS.get(process.returncode or 0, "PDF を読めません(壊れている可能性)")
        raise AttachmentError(message)
    return out.decode("utf-8", "replace")


class AttachmentProcessor:
    def __init__(self, config: AttachmentsConfig) -> None:
        self._max_bytes = config.max_bytes
        self._text = TEXT_EXTENSIONS | {e.lower() for e in config.extra_extensions}

    def precheck(self, attachments: list[Attachment]) -> None:
        """取得する前に、件数、拡張子、申告されたサイズを調べる。"""
        if len(attachments) > MAX_FILES:
            raise AttachmentError(f"添付は {MAX_FILES} 件までです")
        for a in attachments:
            name, ext = safe_filename(a.filename), _extension(a.filename)
            if ext != ".pdf" and ext not in IMAGE_TYPES and ext not in self._text:
                raise AttachmentError(f"{name}: この種類のファイルは使えません")
            if a.size > self._max_bytes:
                raise AttachmentError(f"{name}: {self._max_bytes} バイトまでです")

    async def load(self, attachment: Attachment) -> LoadedAttachment:
        self.precheck([attachment])
        name, ext = safe_filename(attachment.filename), _extension(attachment.filename)
        try:
            data = await attachment.fetch()
        except Exception as e:
            raise AttachmentError(f"{name}: 取得に失敗しました") from e
        if len(data) > self._max_bytes:
            raise AttachmentError(f"{name}: {self._max_bytes} バイトまでです")
        if ext in IMAGE_TYPES:
            mime = IMAGE_TYPES[ext]
            size = image_size(mime, data)
            if size is None or 0 in size:
                raise AttachmentError(f"{name}: 画像を読めません(壊れているか、形式が違います)")
            if size[0] * size[1] > MAX_IMAGE_PIXELS:
                raise AttachmentError(f"{name}: 画像が大きすぎます")
            return LoadedAttachment(name, "image", data, image=ImagePart(mime, data))
        try:
            if ext == ".pdf":
                return LoadedAttachment(name, "pdf", data, text=await extract_pdf(data))
            text = _decode_text(data)
        except AttachmentError as e:
            raise AttachmentError(f"{name}: {e}") from e
        if len(text) > MAX_FILE_CHARS:
            text = text[:MAX_FILE_CHARS] + "\n…(長いため、以降を省略しました)"
        return LoadedAttachment(name, "text", data, text=text)
