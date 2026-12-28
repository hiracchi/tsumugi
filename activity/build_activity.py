"""Discord Activity 用の静的配信 zip (activity/dist/jarvis-activity.zip) を作る。

使い方: python3 activity/build_activity.py
"""

import argparse
import hashlib
import json
import subprocess
import sys
import zipfile
from pathlib import Path

from build import ROOT, replace_once

MAX_FILE_BYTES = 25 * 1024 * 1024
VIEWPORT_META = (
    '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">'
)
ROBOTS_META = '<meta name="robots" content="noindex, nofollow">'
CSP_OLD = (
    "default-src 'none'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "media-src 'self' blob:; "
    "base-uri 'none'; "
    "form-action 'none'"
)
CSP_NEW = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "connect-src 'self'; "
    "media-src 'self' blob:; "
    "base-uri 'none'; "
    "form-action 'none'"
)
HEADERS_TEXT = """\
/*
  X-Robots-Tag: noindex, nofollow
  X-Content-Type-Options: nosniff
  Referrer-Policy: strict-origin-when-cross-origin

/
  Cache-Control: no-cache

/index.html
  Cache-Control: no-cache

/assets/*
  Cache-Control: public, max-age=31536000, immutable
"""


def hashed_asset(stem: str, ext: str, data: bytes) -> tuple[str, bytes]:
    digest = hashlib.sha256(data).hexdigest()[:12]
    return f"assets/{stem}.{digest}.{ext}", data


def format_size(size: int) -> str:
    if size >= 1_000_000:
        return f"{size / 1_000_000:.2f} MB ({size} B)"
    if size >= 1_000:
        return f"{size / 1_000:.1f} KB ({size} B)"
    return f"{size} B"


def build_discord_bundle() -> bytes:
    esbuild = ROOT / "node_modules" / ".bin" / "esbuild"
    if not esbuild.is_file():
        sys.exit("esbuild がありません。activity/ で npm ci --ignore-scripts を実行してください")
    result = subprocess.run(
        [
            str(esbuild),
            str(ROOT / "discord.js"),
            "--bundle",
            "--format=iife",
            "--platform=browser",
            "--target=es2020",
            "--legal-comments=eof",
        ],
        cwd=ROOT,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        sys.exit(f"esbuild の実行に失敗しました: {detail}")
    return result.stdout


def find_license_file(pkg_dir: Path) -> Path | None:
    if not pkg_dir.is_dir():
        return None
    candidates = sorted(
        (
            p
            for p in pkg_dir.iterdir()
            if p.is_file() and p.name.lower().startswith(("license", "licence"))
        ),
        key=lambda p: (len(p.name), p.name.lower()),
    )
    return candidates[0] if candidates else None


def build_licenses() -> bytes:
    lock = json.loads((ROOT / "package-lock.json").read_text(encoding="utf-8"))
    packages = lock.get("packages", {})
    sections: list[str] = []
    for rel_path, meta in sorted(packages.items()):
        if not rel_path.startswith("node_modules/") or meta.get("dev"):
            continue
        pkg_name = rel_path.rsplit("node_modules/", 1)[-1]
        if pkg_name.startswith("@types/"):
            continue
        license_file = find_license_file(ROOT / rel_path)
        if license_file is None:
            sys.exit(f"ライセンスファイルが見つかりません: {pkg_name}")
        text = license_file.read_text(encoding="utf-8").strip()
        if not text:
            sys.exit(f"ライセンス本文が空です: {pkg_name}")
        version = meta.get("version", "")
        sections.append(f"{pkg_name} {version}\n{'=' * 40}\n{text}\n")
    return "\n".join(sections).encode("utf-8")


def main() -> None:
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()
    discord_js = build_discord_bundle()
    licenses_txt = build_licenses()

    # 映像ファイルは公開配信 zip に含めず、取得元は video-source.js に切り離す
    style_path, style_css = hashed_asset("style", "css", (ROOT / "style.css").read_bytes())
    video_source_path, video_source_js = hashed_asset(
        "video-source", "js", (ROOT / "video-source.js").read_bytes()
    )
    diag_path, diag_js = hashed_asset("diag", "js", (ROOT / "diag.js").read_bytes())
    video_picker_path, video_picker_js = hashed_asset(
        "video-picker", "js", (ROOT / "video-picker.js").read_bytes()
    )
    app_path, app_js = hashed_asset("app", "js", (ROOT / "app.js").read_bytes())
    discord_path, discord_js = hashed_asset("discord", "js", discord_js)

    html = (ROOT / "index.html").read_text(encoding="utf-8")
    html = replace_once(html, VIEWPORT_META, f"{VIEWPORT_META}\n{ROBOTS_META}")
    html = replace_once(html, CSP_OLD, CSP_NEW)
    html = replace_once(
        html,
        '<link rel="stylesheet" href="style.css">',
        f'<link rel="stylesheet" href="{style_path}">',
    )
    script_paths = (video_source_path, diag_path, video_picker_path, app_path, discord_path)
    scripts = "\n".join(f'<script src="{path}"></script>' for path in script_paths)
    html = replace_once(
        html,
        '<script src="video-source.js"></script>\n'
        '<script src="diag.js"></script>\n'
        '<script src="video-picker.js"></script>\n'
        '<script src="app.js"></script>',
        scripts,
    )
    index_html = html.encode("utf-8")

    zip_entries: list[tuple[str, bytes]] = [
        ("index.html", index_html),
        ("_headers", HEADERS_TEXT.encode("utf-8")),
        ("THIRD_PARTY_LICENSES.txt", licenses_txt),
        (style_path, style_css),
        (video_source_path, video_source_js),
        (diag_path, diag_js),
        (video_picker_path, video_picker_js),
        (app_path, app_js),
        (discord_path, discord_js),
    ]

    for arcname, data in zip_entries:
        if len(data) > MAX_FILE_BYTES:
            sys.exit(f"25 MiB を超えるファイルがあります: {arcname} ({len(data)} bytes)")

    out = ROOT / "dist" / "jarvis-activity.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w") as zf:
        for arcname, data in zip_entries:
            zf.writestr(arcname, data, compress_type=zipfile.ZIP_DEFLATED)

    print(f"{out.relative_to(ROOT.parent)}: {format_size(out.stat().st_size)}")
    for arcname, data in zip_entries:
        print(f"  {arcname}: {format_size(len(data))}")


if __name__ == "__main__":
    main()
