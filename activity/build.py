"""映像を埋め込んだ 1 ファイル版 activity/dist/jarvis-preview.html を作る(標準ライブラリのみ)。

使い方: python3 activity/build.py [--videos <映像のフォルダ>]
"""

import argparse
import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CLIPS = ("idle", "working", "speaking", "approval", "done", "troubled")


def replace_once(text: str, old: str, new: str) -> str:
    if text.count(old) != 1:
        sys.exit(f"index.html に置き換え先が 1 つだけ必要です: {old}")
    return text.replace(old, new)


def parse_videos_dir(description: str) -> Path:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument(
        "--videos",
        type=Path,
        default=ROOT / "media",
        help="jarvis-<名前>.mp4 があるフォルダ(既定: activity/media)",
    )
    videos: Path = parser.parse_args().videos
    missing = [f"jarvis-{c}.mp4" for c in CLIPS if not (videos / f"jarvis-{c}.mp4").is_file()]
    if missing:
        sys.exit("映像がありません: " + ", ".join(missing))
    return videos


def main() -> None:
    videos = parse_videos_dir(__doc__.splitlines()[0])
    clips = {
        c: base64.b64encode((videos / f"jarvis-{c}.mp4").read_bytes()).decode("ascii")
        for c in CLIPS
    }

    html = (ROOT / "index.html").read_text(encoding="utf-8")
    css = (ROOT / "style.css").read_text(encoding="utf-8")
    video_source_js = (ROOT / "video-source.js").read_text(encoding="utf-8")
    diag_js = (ROOT / "diag.js").read_text(encoding="utf-8")
    video_picker_js = (ROOT / "video-picker.js").read_text(encoding="utf-8")
    js = (ROOT / "app.js").read_text(encoding="utf-8")
    # 1 ファイル版は外部ファイルを読まないので、CSP から 'self' を外す
    html = html.replace("'self' ", "")
    html = replace_once(html, '<link rel="stylesheet" href="style.css">', f"<style>\n{css}</style>")
    html = replace_once(
        html,
        '<script src="video-source.js"></script>',
        f"<script>window.ACTIVITY_CLIPS = {json.dumps(clips)};</script>\n"
        f"<script>\n{video_source_js}</script>",
    )
    html = replace_once(html, '<script src="diag.js"></script>', f"<script>\n{diag_js}</script>")
    html = replace_once(
        html,
        '<script src="video-picker.js"></script>',
        f"<script>\n{video_picker_js}</script>",
    )
    html = replace_once(html, '<script src="app.js"></script>', f"<script>\n{js}</script>")

    out = ROOT / "dist" / "jarvis-preview.html"
    out.parent.mkdir(exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"{out.relative_to(ROOT.parent)}: {out.stat().st_size / 1_000_000:.1f} MB")


if __name__ == "__main__":
    main()
