"""システムプロンプトの読み込み、現在日時の注入、データを囲むタグ(docs/DESIGN.md 4.7 節)。"""

from __future__ import annotations

import secrets
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import yaml

from tsumugi.config.loader import ConfigError

IMAGE_PROMPTS_DIR = Path("/app/prompts")  # Dockerfile がコピーする場所


def default_prompts_dir() -> Path:
    here = Path(__file__).resolve()
    source_root = here.parents[3]
    if here.parents[2].name == "src" and (source_root / "prompts").is_dir():
        return source_root / "prompts"
    return IMAGE_PROMPTS_DIR


def _now() -> datetime:
    return datetime.now().astimezone()


class Prompts:
    def __init__(self, template: str, *, clock: Callable[[], datetime] = _now) -> None:
        self._template = template
        self._clock = clock

    @classmethod
    def load(cls, directory: Path | None = None) -> Prompts:
        path = (directory or default_prompts_dir()) / "system.yaml"
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
            template = data["system"]
        except (OSError, UnicodeDecodeError, yaml.YAMLError, TypeError, KeyError) as e:
            raise ConfigError([f"prompts/system.yaml を読めません: {type(e).__name__}"]) from e
        if not isinstance(template, str) or "{tag}" not in template:
            raise ConfigError(["prompts/system.yaml の system には {tag} が必要です"])
        return cls(template)

    def new_tag(self) -> str:
        """データの側で閉じタグを偽れないように、推測できない名前にする。"""
        return f"data-{secrets.token_hex(8)}"

    def system(self, tag: str) -> str:
        now = self._clock().strftime("%Y-%m-%d(%a) %H:%M %Z(UTC%z)")
        return self._template.replace("{now}", now).replace("{tag}", tag)

    @staticmethod
    def wrap(tag: str, label: str, content: str) -> str:
        return f"<{tag}>\n{label}\n{content}\n</{tag}>"
