from __future__ import annotations

import io
from pathlib import Path

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from tsumugi.config.models import AttachmentsConfig
from tsumugi.core import attachments, pdf_worker
from tsumugi.core.attachments import (
    AttachmentError,
    AttachmentProcessor,
    extract_pdf,
    image_size,
    safe_filename,
)
from tsumugi.core.tools.sysinfo import get_status
from tsumugi.core.types import Attachment


def attachment(name: str, data: bytes, size: int | None = None) -> Attachment:
    async def fetch() -> bytes:
        return data

    return Attachment(name, len(data) if size is None else size, None, fetch)


def pdf(pages: int = 1, *, text: str = "Hello PDF", password: str | None = None) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        page = writer.add_blank_page(200, 200)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})}
        )
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 10 100 Td ({text}) Tj ET".encode())
        page[NameObject("/Contents")] = writer._add_object(stream)
    if password:
        writer.encrypt(password)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def processor(**kw: object) -> AttachmentProcessor:
    return AttachmentProcessor(AttachmentsConfig.model_validate(kw))


async def test_text_and_extensions() -> None:
    p = processor(extra_extensions=[".pdb"])
    loaded = await p.load(attachment("../../x/a.PDB", "原子".encode("cp932")))
    assert (loaded.filename, loaded.kind, loaded.text) == ("a.PDB", "text", "原子")
    long = await p.load(attachment("a.txt", b"x" * 60_000))
    assert long.text is not None
    assert "省略" in long.text


@pytest.mark.parametrize(
    ("name", "data", "expected"),
    [
        ("a.exe", b"x", "この種類"),
        ("a.txt", b"a\0b", "テキストではない"),
        ("a.txt", b"\x81\x20\xff", "文字コード"),
        ("a.png", b"\x89PNG\r\n\x1a\n", "画像を読めません"),
        ("a.jpg", b"\xff\xd8\x00\x00", "画像を読めません"),
        ("a.pdf", b"%PDF-1.7 broken", "PDF を読めません"),
        ("a.pdf", b"", "PDF を読めません"),
    ],
)
async def test_broken_files(name: str, data: bytes, expected: str) -> None:
    with pytest.raises(AttachmentError, match=expected):
        await processor().load(attachment(name, data))


async def test_limits() -> None:
    p = processor(max_bytes=10)
    with pytest.raises(AttachmentError, match="バイトまで"):
        await p.load(attachment("a.txt", b"x" * 11))
    with pytest.raises(AttachmentError, match="バイトまで"):
        await p.load(attachment("a.txt", b"x" * 11, size=1))  # 申告と違う
    with pytest.raises(AttachmentError, match="件まで"):
        p.precheck([attachment("a.txt", b"")] * 6)

    async def fail() -> bytes:
        raise OSError

    with pytest.raises(AttachmentError, match="取得に失敗"):
        await p.load(Attachment("a.txt", 1, None, fail))
    png = b"\x89PNG\r\n\x1a\n\0\0\0\rIHDR" + (100_000).to_bytes(4) * 2
    with pytest.raises(AttachmentError, match="大きすぎます"):
        await processor().load(attachment("a.png", png))


def test_image_sizes() -> None:
    gif = b"GIF89a" + (3).to_bytes(2, "little") + (4).to_bytes(2, "little")
    assert image_size("image/gif", gif) == (3, 4)
    jpeg = (
        b"\xff\xd8\xff\xff\xd0\xff\xe0\x00\x04ab\xff\xc0\x00\x11\x08"
        + (4).to_bytes(2)
        + (3).to_bytes(2)
        + bytes(10)
    )
    assert image_size("image/jpeg", jpeg) == (3, 4)
    assert image_size("image/jpeg", b"\xff\xd8\xff\xe0\x00\x00" + bytes(8)) is None
    head = b"RIFF\0\0\0\0WEBP"
    vp8x = head + b"VP8X" + bytes(8) + (2).to_bytes(3, "little") + (3).to_bytes(3, "little")
    assert image_size("image/webp", vp8x) == (3, 4)
    vp8 = head + b"VP8 " + bytes(7) + b"\x9d\x01\x2a" + b"\x03\x00\x04\x00"
    assert image_size("image/webp", vp8) == (3, 4)
    vp8l = head + b"VP8L" + bytes(4) + b"\x2f" + (2 | 3 << 14).to_bytes(4, "little") + bytes(5)
    assert image_size("image/webp", vp8l) == (3, 4)
    assert image_size("image/webp", head + b"XXXX" + bytes(20)) is None
    assert image_size("image/webp", head) is None
    assert image_size("image/png", gif) is None
    assert safe_filename("a\u202eb\n.txt") == "ab.txt"
    assert safe_filename("") == "file"


async def test_pdf(monkeypatch: pytest.MonkeyPatch) -> None:
    loaded = await processor().load(attachment("a.pdf", pdf()))
    assert loaded.text is not None
    assert "Hello PDF" in loaded.text
    with pytest.raises(AttachmentError, match="暗号化"):
        await processor().load(attachment("a.pdf", pdf(password="p")))
    with pytest.raises(AttachmentError, match="ページまで"):
        await processor().load(attachment("a.pdf", pdf(attachments.MAX_PDF_PAGES + 1)))
    with pytest.raises(AttachmentError, match="時間切れ"):
        await extract_pdf(pdf(), timeout_sec=0)


def test_pdf_worker_functions() -> None:
    assert "Hello" in pdf_worker.extract(pdf(2), 10, 1000)
    assert len(pdf_worker.extract(pdf(3), 10, 5).replace("\n", "")) == 5
    for data, pages, code in (
        (pdf(2), 1, pdf_worker.EXIT_TOO_MANY_PAGES),
        (pdf(password="p"), 1, pdf_worker.EXIT_ENCRYPTED),
    ):
        with pytest.raises(pdf_worker.PdfRefused) as error:
            pdf_worker.extract(data, pages, 100)
        assert error.value.code == code


async def test_sysinfo(tmp_path: Path) -> None:
    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal: 2097152 kB\nMemAvailable: 1048576 kB\n\n")
    smi = tmp_path / "nvidia-smi"
    smi.write_text("#!/bin/sh\necho 'FakeGPU, 1 %'\n")
    smi.chmod(0o700)
    result = await get_status(meminfo=meminfo, nvidia_smi=str(smi))
    assert "1.0 GiB / 2.0 GiB" in result.content
    assert "FakeGPU" in result.content
    smi.write_text("#!/bin/sh\nexit 1\n")
    result = await get_status(meminfo=tmp_path / "none", nvidia_smi=str(smi))
    assert "メモリ: 取得できません" in result.content
    assert "GPU: 取得できません" in result.content
    missing = await get_status(nvidia_smi=str(tmp_path / "none"))
    assert "GPU: 取得できません" in missing.content
