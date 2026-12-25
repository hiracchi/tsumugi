"""名前付きプリセットと、フォールバック(docs/DESIGN.md 3.2 節、4.6 節)。"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from tsumugi.config.models import LLMConfig
from tsumugi.core.llm.base import LLMError, LLMMessage, LLMProvider, LLMReply, ToolSpec
from tsumugi.core.llm.gemini import GeminiProvider
from tsumugi.core.llm.openai_compat import OpenAICompatProvider

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_SEC = 300.0


@dataclass(frozen=True)
class Preset:
    name: str
    provider: str
    model: str
    cloud: bool = False
    vision: bool = False
    timeout_sec: float | None = None


class PresetRegistry:
    def __init__(self, config: LLMConfig) -> None:
        self.default = config.default_preset
        self.requires_cloud_approval = config.cloud_requires_admin_approval
        self._fallback = config.fallback_preset if config.allow_cloud_fallback else None
        self._presets = {
            name: Preset(name, p.provider, p.model, p.cloud, p.vision, p.timeout_sec)
            for name, p in config.presets.items()
        }

    def names(self) -> list[str]:
        return list(self._presets)

    def get(self, name: str | None) -> Preset:
        """None なら既定。ないものは KeyError。"""
        return self._presets[self.default if name is None else name]

    def fallback_for(self, preset: Preset, *, has_images: bool) -> Preset | None:
        """自動で切り替えてよいクラウドのプリセット。なければ None。

        クラウドに admin の承認が必要なインスタンスでは、承認なしに外部へ送ることになるので、
        切り替えない。
        """
        if self._fallback is None or self.requires_cloud_approval or preset.cloud:
            return None
        fallback = self._presets[self._fallback]
        if has_images and not fallback.vision:
            return None
        return fallback


def build_providers(config: LLMConfig, env: Mapping[str, str]) -> dict[str, LLMProvider]:
    providers: dict[str, LLMProvider] = {}
    for name, p in config.providers.items():
        key = env[p.api_key_env] if p.api_key_env else None
        if p.kind == "gemini":
            assert key is not None  # 設定の検証で保証される
            providers[name] = GeminiProvider(key)
        else:
            assert p.base_url is not None
            providers[name] = OpenAICompatProvider(p.base_url, key)
    return providers


class LLMSession:
    """1 タスク分の呼び出し先。失敗したら、許される場合だけ、クラウドに切り替える。"""

    def __init__(
        self,
        registry: PresetRegistry,
        providers: Mapping[str, LLMProvider],
        preset: Preset,
        *,
        has_images: bool,
        on_fallback: Callable[[Preset], Awaitable[None]],
    ) -> None:
        self.preset = preset
        self._registry = registry
        self._providers = providers
        self._has_images = has_images
        self._on_fallback = on_fallback

    @property
    def cloud(self) -> bool:
        return self.preset.cloud

    async def chat(
        self, messages: list[LLMMessage], tools: list[ToolSpec], *, may_fallback: bool
    ) -> LLMReply:
        try:
            return await self._call(messages, tools)
        except LLMError as e:
            fallback = self._registry.fallback_for(self.preset, has_images=self._has_images)
            if not may_fallback or fallback is None:
                raise
            logger.warning("%s に失敗したので、%s に切り替えます", self.preset.name, fallback.name)
            # 通知できなければ、切り替えない(例外をそのまま上げる)
            await self._on_fallback(fallback)
            self.preset = fallback
            try:
                return await self._call(messages, tools)
            except LLMError as again:
                raise again from e

    async def _call(self, messages: list[LLMMessage], tools: list[ToolSpec]) -> LLMReply:
        preset = self.preset
        return await self._providers[preset.provider].chat(
            messages,
            tools,
            model=preset.model,
            timeout_sec=preset.timeout_sec or DEFAULT_TIMEOUT_SEC,
        )
