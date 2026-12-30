"""bot に返す外部の文章から、手元の絶対パスを消す(docs/AGENT_HUB.md 5.3 節)。

作業場所のパスはキー名に、残ったホームフォルダのパスは `~` にする。似た名前の別のフォルダを、
途中で切って置き換えない。長さを切る前に使う。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

# 「英数字」は ASCII だけ(日本語が直後に続く場合は、置き換える)
_BEFORE_WORKSPACE = r"(?<![A-Za-z0-9_.\-])"
_AFTER_WORKSPACE = r"(?![A-Za-z0-9_\-]|\.[A-Za-z0-9_])"
_AFTER_HOME = r"(?![A-Za-z0-9_\-]|\.[A-Za-z0-9])"
# `/` を `-` にした形は、後ろに下の階層が `-` で続くので、`-` は許す
_AFTER_DASHED_HOME = r"(?![A-Za-z0-9_]|\.[A-Za-z0-9])"


def _variants(path: Path) -> list[str]:
    """指定されたパスと、解決した実体のパス。ファイルシステムの先頭だけのパスは除く。"""
    found = dict.fromkeys((path, path.resolve()))
    return [str(p) for p in found if p.is_absolute() and len(p.parts) > 1]


class Scrubber:
    """パスは作成時に解決する。呼び出しは、文字列の置き換えだけを行う。"""

    def __init__(self, workspaces: Mapping[str, Path], home: Path) -> None:
        found = [(text, key) for key, path in workspaces.items() for text in _variants(path)]
        # 長いパスから先に置き換える
        found.sort(key=lambda item: len(item[0]), reverse=True)
        self._rules = [
            (re.compile(_BEFORE_WORKSPACE + re.escape(text) + _AFTER_WORKSPACE), key)
            for text, key in found
        ]
        homes = sorted(_variants(home), key=len, reverse=True)
        self._rules += [(re.compile(re.escape(text) + _AFTER_HOME), "~") for text in homes]
        self._rules += [
            (re.compile(re.escape(text.replace("/", "-")) + _AFTER_DASHED_HOME), "~")
            for text in homes
        ]

    def __call__(self, text: str) -> str:
        for pattern, replacement in self._rules:
            text = pattern.sub(replacement, text)
        return text


__all__ = ["Scrubber"]
