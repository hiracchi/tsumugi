"""bot とブリッジの両方を動かす結合テスト(本物の Unix ソケット、偽の接続先)。"""

from __future__ import annotations

import os
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.conftest import ALICE, BOB
from tests.fakes.backend import FakeBackend
from tests.integration.harness import Factory
from tests.integration.test_hub_discord import INSTRUCTION, Hub, hub_config
from tests.unit.test_bridge import TOKEN, Running, Site
from tsumugi import cli
from tsumugi.backends.bridge_client import BridgeBackend
from tsumugi.config.loader import LoadedConfig
from tsumugi.config.models import TsumugiConfig
from tsumugi.core.hub import SessionRef

from .harness import raw_config


@pytest.fixture
def site() -> Iterator[Site]:
    with tempfile.TemporaryDirectory(prefix="hb-") as root:
        yield Site(Path(root))


@pytest.fixture
async def running(site: Site) -> AsyncIterator[Running]:
    run = Running(site)
    yield run
    await run.close()


async def connect(make: Factory, site: Site, backend: FakeBackend) -> Hub:
    harness = await make("personal", change=hub_config, hub_backends={"orca": site.client()})
    hub = Hub(harness, backend)
    await hub.settle()
    return hub


async def test_start_to_close_through_the_bridge(
    make: Factory, site: Site, running: Running
) -> None:
    backend = FakeBackend(name="orca")
    await running.start(backend)
    hub = await connect(make, site, backend)
    thread = await hub.start()
    assert backend.calls[[c.op for c in backend.calls].index("start")].args["instruction"] == (
        INSTRUCTION
    )
    await hub.emit(thread, "idle", message="ブリッジ経由の返事")
    assert "ブリッジ経由の返事" in hub.texts(thread)
    await hub.post(thread, "次の指示")
    assert backend.sent[-1][1] == "次の指示"

    async def agent(action: str) -> None:
        await hub.h.send(ALICE, "", command="agent", args={"action": action}, thread_id=thread)
        await hub.settle()

    await agent("stop")
    hub.h.on_approval(ALICE)
    await agent("resume")
    await agent("close")
    assert await hub.open_count() == 0
    assert hub.ops("start") == 1
    assert hub.ops("resume") == 1
    assert hub.llm_calls() == 0
    assert await hub.h.core.audit.verify()


async def test_bridge_down_and_restarted(make: Factory, site: Site, running: Running) -> None:
    backend = FakeBackend(name="orca")
    server = await running.start(backend)
    hub = await connect(make, site, backend)
    thread = await hub.start()
    await server.close()

    await hub.h.ask(BOB, "会話は使える", command=None)
    assert hub.llm_calls() == 1
    await hub.post(thread, "届かない指示")
    assert "切断中" in hub.texts(thread)[-1]
    failed = await hub.start()  # ブリッジがないので、開始は失敗する
    assert "開始に失敗しました" in hub.texts(failed)[-1]
    assert await hub.open_count() == 1
    assert hub.ops("stop") == 0

    await running.start(backend)
    external = await hub.external_id(thread)
    backend.add_event(SessionRef("orca", external), "idle", message="戻った後の返事")
    # 定期の確認は間隔を延ばして再接続する。指示の投稿は、待たずに状態を取り直す
    await hub.post(thread, "戻った後の指示")
    assert "戻った後の返事" in hub.texts(thread)
    assert backend.sent[-1][1] == "戻った後の指示"


async def test_threads_stay_blocked_after_hub_is_disabled(
    make: Factory, site: Site, running: Running
) -> None:
    backend = FakeBackend(name="orca")
    await running.start(backend)
    hub = await connect(make, site, backend)
    thread = await hub.start()
    await hub.h.core.stop()

    def disabled(raw: dict[str, Any]) -> None:
        hub_config(raw)
        raw["hub"]["enabled"] = False

    for change in (disabled, lambda raw: None):
        harness = await make("personal", change=change)
        assert harness.core.hub is None
        calls = list(backend.calls)
        for principal in (ALICE, BOB):
            await harness.send(principal, "指示のつもり", command=None, thread_id=thread)
            assert "Hub は無効です" in harness.adapter.sent[-1][1]
        await harness.send(ALICE, "コマンドでも", thread_id=thread)
        assert "Hub は無効です" in harness.adapter.sent[-1][1]
        assert harness.local_llm.calls == []
        assert backend.calls == calls
        await harness.ask(ALICE, "ほかのスレッドは普通の会話", command=None, thread_id="555")
        assert len(harness.local_llm.calls) == 1
        await harness.core.stop()


def loaded(tmp_path: Path, change: Any) -> LoadedConfig:
    raw = raw_config(tmp_path, "personal")
    change(raw)
    config = TsumugiConfig.model_validate(raw)
    return LoadedConfig(config, tmp_path / "c.yaml", env={"T_HUB": TOKEN})


def test_run_passes_the_bridge_client_only_when_enabled(tmp_path: Path) -> None:
    backends = cli.create_hub_backends(loaded(tmp_path, hub_config))
    assert backends is not None
    assert list(backends) == ["orca"]
    assert isinstance(backends["orca"], BridgeBackend)
    assert cli.create_hub_backends(loaded(tmp_path, lambda raw: None)) is None

    def disabled(raw: dict[str, Any]) -> None:
        hub_config(raw)
        raw["hub"]["enabled"] = False

    assert cli.create_hub_backends(loaded(tmp_path, disabled)) is None
    assert os.environ.get("T_HUB") is None
