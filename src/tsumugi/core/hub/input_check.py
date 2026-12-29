"""外部エージェントに送る文字列の検査(docs/AGENT_HUB.md 5.3 節)。

端末型の接続先では、文字列がそのまま入力欄に入る。外部側の確認を飛ばしうる入力(シェルの直接
実行、コマンド、記憶への書き込み、キー操作)は、指示として送らない。bot 側とブリッジ側の両方で使う。
"""

from __future__ import annotations

import unicodedata


def unsafe_input_reason(text: str) -> str | None:
    """送れない理由を返す。送れるなら None。"""
    for char in text:
        if char not in "\n\t" and unicodedata.category(char) in {"Cc", "Cs"}:
            return "制御文字は送れません"
    # 全角の記号も同じ扱いにできるように、正規化してから調べる
    normalized = unicodedata.normalize("NFKC", text)
    lines = [line.lstrip() for line in normalized.split("\n")]
    if any(line.startswith("!") for line in lines):
        return "`!` で始まる行は送れません(外部でシェルを直接実行する入力になりえます)"
    first = next((line for line in lines if line), "")
    if first.startswith(("/", "#")):
        return "先頭が `/` か `#` の指示は送れません(外部のコマンドになりえます)"
    return None
