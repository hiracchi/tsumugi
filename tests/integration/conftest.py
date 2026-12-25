from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from tests.integration.harness import Factory, Harness, build


@pytest.fixture
async def make(tmp_path: Path) -> AsyncIterator[Factory]:
    opened: list[Harness] = []

    async def factory(profile: str = "lab", *, name: str = "data", **kwargs: Any) -> Harness:
        harness = await build(tmp_path / name, profile, **kwargs)
        opened.append(harness)
        return harness

    yield factory
    for harness in opened:
        await harness.core.stop()


@pytest.fixture
async def harness(make: Factory) -> Harness:
    return await make()
