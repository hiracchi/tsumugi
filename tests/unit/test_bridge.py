"""hub-bridge と `BridgeBackend`。本物の Unix ソケットを一時フォルダに作り、偽の接続先を使う。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import socket
import tempfile
import threading
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.fakes.backend import DEFAULT_CAPABILITIES, FakeBackend
from tsumugi import cli
from tsumugi.backends import wire
from tsumugi.backends.bridge_client import BridgeBackend
from tsumugi.backends.bridge_config import BridgeConfig, LoadedBridgeConfig, load_bridge_config
from tsumugi.backends.bridge_server import MAX_CONNECTIONS, BridgeServer, run_bridge
from tsumugi.config.loader import ConfigError, DataDirLock
from tsumugi.core.hub import (
    BackendError,
    BackendOfflineError,
    Capabilities,
    OutcomeUnknownError,
    PendingPrompt,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
)

TOKEN = "t" * 40
BODY = "MARKER-BODY 指示の本文"
DENY_ONLY = Capabilities(
    approval="deny_only",
    question=True,
    interrupt=True,
    stop=True,
    resume=True,
    log=True,
    event_stream=True,
)


class Site:
    """ソケットと状態のディレクトリを、短いパスの一時フォルダに作る。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sock_dir = root / "s"
        self.state_dir = root / "state"
        self.workspace = root / "ws"
        for path, mode in (
            (self.sock_dir, 0o750),
            (self.state_dir, 0o700),
            (self.workspace, 0o700),
        ):
            path.mkdir()
            path.chmod(mode)
        self.socket = self.sock_dir / "b.sock"

    def data(self, **changes: Any) -> dict[str, Any]:
        data = {
            "version": 1,
            "socket": str(self.socket),
            "socket_gid": os.getgid(),
            "state_dir": str(self.state_dir),
            "token_env": "T_BRIDGE",
            "workspaces": {"tsumugi": str(self.workspace), "docs": str(self.workspace)},
        }
        return {**data, **changes}

    def loaded(self, **changes: Any) -> LoadedBridgeConfig:
        config = BridgeConfig.model_validate(self.data(**changes))
        return LoadedBridgeConfig(config, TOKEN.encode())

    def client(self, token: str = TOKEN, **kw: Any) -> BridgeBackend:
        return BridgeBackend(self.socket, token, **kw)


class Running:
    def __init__(self, site: Site) -> None:
        self.place = site
        self.servers: list[BridgeServer] = []

    async def start(
        self, backend: FakeBackend, server_args: dict[str, Any] | None = None, **changes: Any
    ) -> BridgeServer:
        server = BridgeServer(self.place.loaded(**changes), backend, **(server_args or {}))
        await server.start()
        self.servers.append(server)
        return server

    async def close(self) -> None:
        for server in self.servers:
            await server.close()


@pytest.fixture
def site() -> Iterator[Site]:
    with tempfile.TemporaryDirectory(prefix="hb-") as root:
        yield Site(Path(root))


@pytest.fixture
async def running(site: Site) -> AsyncIterator[Running]:
    run = Running(site)
    yield run
    await run.close()


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(name="orca")


@pytest.fixture
async def client(site: Site, running: Running, backend: FakeBackend) -> BridgeBackend:
    await running.start(backend)
    return site.client()


async def start(client: BridgeBackend, request_id: str = "r1", ws: str = "tsumugi") -> SessionRef:
    return await client.start(workspace_key=ws, agent=None, instruction=BODY, request_id=request_id)


async def raw(site: Site, data: bytes, *, close_write: bool = False) -> dict[str, Any] | None:
    reader, writer = await asyncio.open_unix_connection(site.socket)
    try:
        writer.write(data)
        await writer.drain()
        if close_write:
            writer.write_eof()
        async with asyncio.timeout(5):
            line = await reader.read()
    except ConnectionError:
        return None
    finally:
        writer.close()
    return json.loads(line) if line else None


def request(op: str, params: dict[str, Any], **changes: Any) -> bytes:
    body = {"v": 1, "token": TOKEN, "op": op, "params": params, **changes}
    return (json.dumps(body) + "\n").encode()


def ops(backend: FakeBackend) -> list[str]:
    return [o for o in backend.called_ops() if o != "capabilities"]


# ---- 通常の操作 ----


async def test_all_operations(client: BridgeBackend, backend: FakeBackend) -> None:
    assert await client.capabilities() == DEFAULT_CAPABILITIES
    ref = await start(client)
    assert ref.backend == "orca"
    fake = SessionRef("orca", ref.external_id)
    question = PendingPrompt("q1", "question", "どれ?", ("a", "b"), complete=True)
    approval = PendingPrompt("a1", "approval", "消す?")
    first = backend.add_event(fake, "waiting_input", prompt=question)
    second = backend.add_event(fake, "waiting_approval", message="返事", prompt=approval)
    backend.append_log(fake, "0123456789")

    assert [e async for e in client.events(ref, after=None)] == [first, second]
    assert [e async for e in client.events(ref, after=first.cursor)] == [second]
    assert await client.status(ref) == second
    assert await client.read_log(ref, limit=4) == "6789"
    await client.send(ref, "続けて", request_id="r2")
    await client.answer(ref, "q1", "a")
    await client.decide(ref, "a1", allow=True)
    await client.interrupt(ref)
    await client.stop(ref)
    resumed = await client.resume(ref, request_id="r3")
    assert resumed.external_id != ref.external_id
    assert backend.answers
    assert backend.decisions == [(fake, "a1", True)]


async def test_errors_become_the_matching_exceptions(
    client: BridgeBackend, backend: FakeBackend
) -> None:
    ref = await start(client)
    for error in (BackendError("x"), UnsupportedOperationError("x"), UnknownSessionError("x")):
        backend.fail_next("interrupt", error)
        with pytest.raises(type(error)):
            await client.interrupt(ref)
    backend.fail_next("send", BackendOfflineError("MARKER-SECRET-TEXT"))
    with pytest.raises(BackendOfflineError) as ei:
        await client.send(ref, "x", request_id="r2")
    assert "MARKER" not in str(ei.value)
    backend.fail_next("send", OutcomeUnknownError("x"))
    with pytest.raises(OutcomeUnknownError):
        await client.send(ref, "x", request_id="r3")
    backend.fail_next("send", RuntimeError("x"))
    with pytest.raises(OutcomeUnknownError):
        await client.send(ref, "x", request_id="r4")
    backend.fail_next("status", RuntimeError("x"))
    with pytest.raises(BackendError):
        await client.status(ref)
    backend.fail_next("capabilities", RuntimeError("x"))
    with pytest.raises(BackendOfflineError):
        await client.interrupt(ref)
    with pytest.raises(UnknownSessionError):
        await client.status(SessionRef("other", ref.external_id))


async def test_long_output_is_cut(client: BridgeBackend, backend: FakeBackend) -> None:
    ref = await start(client)
    fake = SessionRef("orca", ref.external_id)
    long = "長" * (wire.MAX_MESSAGE_CHARS + 10)
    for index in range(4):
        prompt = PendingPrompt(f"p{index}", "approval", "x" * 5000, complete=True)
        backend.add_event(fake, "idle", message=long, prompt=prompt)
    events = [e async for e in client.events(ref, after=None)]
    assert 0 < len(events) < 4  # 応答に収まる分だけ。続きは cursor の後から読む
    assert events[0].message is not None
    assert len(events[0].message) == wire.MAX_MESSAGE_CHARS
    assert events[0].prompt is not None
    assert events[0].prompt.complete is False
    rest = [e async for e in client.events(ref, after=events[-1].cursor)]
    assert rest
    assert rest[0].cursor > events[-1].cursor


async def test_wire_omits_note_when_none_and_passes_rejected(
    client: BridgeBackend, site: Site, backend: FakeBackend
) -> None:
    ref = await start(client)
    fake = SessionRef("orca", ref.external_id)
    first = backend.add_event(fake, "idle", message="通常")
    raw_status = await raw(site, request("status", {"external_id": ref.external_id}))
    assert raw_status is not None
    assert "note" not in raw_status["result"]
    raw_events = await raw(site, request("events", {"external_id": ref.external_id, "after": None}))
    assert raw_events is not None
    assert "note" not in raw_events["result"]["events"][0]
    parsed = wire.EventModel.model_validate(raw_events["result"]["events"][0])
    assert parsed.note is None

    second = backend.add_event(fake, "idle", note="rejected")
    raw_rejected = await raw(
        site, request("events", {"external_id": ref.external_id, "after": first.cursor})
    )
    assert raw_rejected is not None
    assert raw_rejected["result"]["events"][0]["note"] == "rejected"
    assert [e async for e in client.events(ref, after=None)] == [first, second]
    assert (await client.status(ref)).note == "rejected"


# ---- 認証と形式 ----


@pytest.mark.parametrize("token", ["", "wrong" * 10, TOKEN[:-1], TOKEN + "x"])
async def test_bad_token_runs_nothing(
    client: BridgeBackend, site: Site, backend: FakeBackend, token: str
) -> None:
    with pytest.raises(BackendOfflineError, match="unauthorized"):
        await start(site.client(token))
    assert backend.calls == []


VALID_START = {"workspace_key": "tsumugi", "agent": None, "instruction": "x", "request_id": "r"}


@pytest.mark.parametrize(
    "data",
    [
        b"not json\n",
        b"[]\n",
        b'{"v":1,"v":1}\n',
        b"\xff\xfe\n",
        b"[" * 100_000 + b"\n",
        (json.dumps({"v": 1, "op": "capabilities", "params": {}}) + "\n").encode(),
        request("capabilities", {}, v=2),
        request("capabilities", {}, extra=1),
        request("shell", {"command": "id"}),
        request("capabilities", {"x": 1}),
        request("start", {**VALID_START, "path": "/tmp"}),
        request("start", {**VALID_START, "command": ["sh"]}),
        request("start", {**VALID_START, "hooks": {}}),
        request("start", {**VALID_START, "agent": "claude --dangerously-skip-permissions"}),
        request("start", {**VALID_START, "workspace_key": "../x"}),
        request("start", {**VALID_START, "request_id": "a b"}),
        request("start", {**VALID_START, "instruction": "x" * (wire.MAX_TEXT_CHARS + 1)}),
        request("start", {**VALID_START, "instruction": ""}),
        request("status", {"external_id": "a;rm"}),
        request("status", {"external_id": "x" * 129}),
        request("events", {"external_id": "s", "after": "a b"}),
        request("read_log", {"external_id": "s", "limit": "1"}),
        request("read_log", {"external_id": "s", "limit": -1}),
        request("decide", {"external_id": "s", "prompt_id": "p", "allow": 1}),
    ],
)
async def test_malformed_requests_are_refused(
    client: BridgeBackend, site: Site, backend: FakeBackend, data: bytes
) -> None:
    assert await raw(site, data) == {
        "ok": False,
        "error": {"code": "bad_request", "reason": None},
    }
    assert backend.calls == []


async def test_oversized_and_truncated_requests_run_nothing(
    client: BridgeBackend, site: Site, backend: FakeBackend
) -> None:
    big = await raw(site, b"x" * (wire.MAX_REQUEST_BYTES + 100) + b"\n")
    assert big is None or big["error"]["code"] == "bad_request"
    # 改行まで届いていない要求は、中身が正しくても実行しない
    assert await raw(site, request("start", VALID_START)[:-1], close_write=True) is None
    assert backend.calls == []
    assert await client.capabilities() == DEFAULT_CAPABILITIES


async def test_client_refuses_to_send_oversized(client: BridgeBackend) -> None:
    with pytest.raises(BackendError, match="大きすぎ"):
        await client.send(SessionRef("orca", "s"), "x" * wire.MAX_REQUEST_BYTES, request_id="r")


async def test_logs_have_no_token_or_body(
    client: BridgeBackend,
    site: Site,
    backend: FakeBackend,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    ref = await start(client)
    await client.send(ref, "MARKER-SECOND", request_id="r2")
    backend.fail_next("send", RuntimeError("MARKER-EXCEPTION"))
    with pytest.raises(OutcomeUnknownError):
        await client.send(ref, "MARKER-THIRD", request_id="r3")
    with pytest.raises(BackendOfflineError):
        await site.client("MARKER-WRONG-TOKEN" * 3).capabilities()
    await raw(site, b"MARKER-GARBAGE\n")
    text = caplog.text + (site.state_dir / "bridge.log").read_text("utf-8")
    assert "start" in text
    assert TOKEN not in text
    assert "MARKER" not in text
    database = (site.state_dir / "bridge.db").read_bytes()
    assert b"MARKER" not in database
    assert TOKEN.encode() not in database
    assert (site.state_dir / "bridge.db").stat().st_mode & 0o077 == 0
    assert (site.state_dir / "bridge.log").stat().st_mode & 0o077 == 0


# ---- 範囲の制限 ----


async def test_only_sessions_started_by_the_bridge(
    client: BridgeBackend, backend: FakeBackend
) -> None:
    other = await backend.start(
        workspace_key="tsumugi", agent=None, instruction="ホストの別の作業", request_id="x"
    )
    ref = SessionRef("orca", other.external_id)
    calls = len(backend.calls)
    for operation in (
        lambda: client.send(ref, "x", request_id="r2"),
        lambda: client.stop(ref),
        lambda: client.status(ref),
        lambda: client.interrupt(ref),
        lambda: client.answer(ref, "p", "x"),
        lambda: client.decide(ref, "p", allow=False),
        lambda: client.read_log(ref, limit=10),
        lambda: client.resume(ref, request_id="r3"),
        lambda: anext(aiter(client.events(ref, after=None))),
    ):
        with pytest.raises(UnknownSessionError):
            await operation()
    assert len(backend.calls) == calls


async def test_allow_is_refused_unless_the_backend_relays(site: Site, running: Running) -> None:
    backend = FakeBackend(name="orca", capabilities=DENY_ONLY)
    await running.start(backend)
    client = site.client()
    ref = await start(client)
    backend.add_event(
        SessionRef("orca", ref.external_id),
        "waiting_approval",
        prompt=PendingPrompt("a1", "approval", "x"),
    )
    with pytest.raises(UnsupportedOperationError):
        await client.decide(ref, "a1", allow=True)
    assert "decide" not in backend.called_ops()
    await client.decide(ref, "a1", allow=False)


async def test_unsupported_capabilities_are_enforced(site: Site, running: Running) -> None:
    none = Capabilities("none", False, False, False, False, False, False)
    backend = FakeBackend(name="orca", capabilities=none)
    await running.start(backend)
    client = site.client()
    ref = await start(client)
    for operation in (
        lambda: client.stop(ref),
        lambda: client.interrupt(ref),
        lambda: client.answer(ref, "p", "x"),
        lambda: client.decide(ref, "p", allow=False),
        lambda: client.read_log(ref, limit=1),
        lambda: client.resume(ref, request_id="r2"),
        lambda: anext(aiter(client.events(ref, after=None))),
    ):
        with pytest.raises(UnsupportedOperationError):
            await operation()
    assert ops(backend) == ["start"]


async def test_removed_workspace_can_only_be_stopped_and_read(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    server = await running.start(backend)
    client = site.client()
    ref = await start(client, ws="docs")
    await server.close()
    await running.start(backend, workspaces={"tsumugi": str(site.workspace)})
    for operation in (
        lambda: client.send(ref, "x", request_id="r2"),
        lambda: client.resume(ref, request_id="r3"),
        lambda: client.answer(ref, "p", "x"),
        lambda: client.decide(ref, "p", allow=False),
    ):
        with pytest.raises(BackendError, match="unknown_workspace"):
            await operation()
    with pytest.raises(BackendError, match="unknown_workspace"):
        await start(client, "r4", ws="docs")
    assert ops(backend) == ["start"]
    await client.status(ref)
    await client.stop(ref)
    assert ops(backend)[-1] == "stop"


async def test_session_limit_and_release(client: BridgeBackend, backend: FakeBackend) -> None:
    first = await start(client, "r1")
    second = await start(client, "r2")
    backend.add_event(SessionRef("orca", first.external_id), "running")
    backend.add_event(SessionRef("orca", second.external_id), "running")
    with pytest.raises(BackendError, match="session_limit"):
        await start(client, "r3")
    assert ops(backend).count("start") == 2
    # 終わったセッションは、上限に達したときに確かめて空ける
    backend.add_event(SessionRef("orca", first.external_id), "failed")
    await start(client, "r3")
    # 停止しても空く
    await client.stop(second)
    await start(client, "r4")
    with pytest.raises(BackendError, match="session_limit"):
        await client.resume(second, request_id="r5")
    backend.forget(SessionRef("orca", first.external_id))


async def test_concurrent_starts_respect_the_limit(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    await running.start(backend, max_sessions=1)
    client = site.client()
    results = await asyncio.gather(start(client, "r1"), start(client, "r2"), return_exceptions=True)
    assert sum(isinstance(r, SessionRef) for r in results) == 1
    assert ops(backend).count("start") == 1


async def test_rate_limit_does_not_block_stop(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    now = [0.0]
    await running.start(backend, server_args={"clock": lambda: now[0]})
    client = site.client()
    ref = await start(client)
    for index in range(29):
        await client.send(ref, "x", request_id=f"s{index}")
    with pytest.raises(BackendError, match="rate_limited"):
        await client.send(ref, "x", request_id="over")
    await client.stop(ref)
    now[0] = 61.0
    await client.send(ref, "x", request_id="later")
    for _ in range(40):
        with pytest.raises((BackendOfflineError, BackendError)):
            await site.client("z" * 40).capabilities()
    assert await client.capabilities() == DEFAULT_CAPABILITIES


async def test_too_many_connections_answers_busy(
    client: BridgeBackend, site: Site, backend: FakeBackend
) -> None:
    idle = [await asyncio.open_unix_connection(site.socket) for _ in range(MAX_CONNECTIONS)]
    await asyncio.sleep(0.05)
    with pytest.raises(BackendOfflineError, match="busy"):
        await start(client)
    assert backend.calls == []
    for _, writer in idle:
        writer.close()
    await asyncio.sleep(0.05)
    await start(client)


UNSAFE = [
    "! rm -rf x",
    "調べて\n  !curl example.com",
    "！全角の感嘆符",
    "/permissions",
    "  /config",
    "\n# 覚えて",
    "中断\x03",
    "\x1b[Z",
    "消す\x7f",
    "行\r次",
]


@pytest.mark.parametrize("text", UNSAFE)
async def test_text_that_could_skip_confirmation_is_refused(
    client: BridgeBackend, backend: FakeBackend, text: str
) -> None:
    ref = await start(client)
    for operation in (
        lambda: client.send(ref, text, request_id="s1"),
        lambda: client.answer(ref, "q1", text),
        lambda: client.start(
            workspace_key="tsumugi", agent=None, instruction=text, request_id="r9"
        ),
    ):
        with pytest.raises(BackendError, match="bad_request"):
            await operation()
    assert ops(backend) == ["start"]


async def test_ordinary_text_is_accepted(client: BridgeBackend, backend: FakeBackend) -> None:
    ref = await start(client)
    text = "テストを直して!\n\t対象: src/a.py\n# 見出し\n/tmp は使わない"
    await client.send(ref, text, request_id="s1")
    assert backend.sent == [(SessionRef("orca", ref.external_id), text)]


async def test_sending_to_an_ended_session_counts_against_the_limit(
    client: BridgeBackend, backend: FakeBackend
) -> None:
    first = await start(client, "r1")
    await client.stop(first)
    for request_id in ("r2", "r3"):
        ref = await start(client, request_id)
        backend.add_event(SessionRef("orca", ref.external_id), "running")
    with pytest.raises(BackendError, match="session_limit"):
        await client.send(first, "再び動かす", request_id="s1")
    assert backend.sent == []


@pytest.mark.parametrize("name", ["state", "s", "."])
def test_workspace_must_not_overlap_the_bridge(site: Site, name: str) -> None:
    path = write_config(site, site.data(workspaces={"bad": str(site.root / name)}))
    with pytest.raises(ConfigError, match="重ならない"):
        load_bridge_config(path, {"T_BRIDGE": TOKEN})


def test_config_file_inside_a_workspace_is_refused(site: Site) -> None:
    path = site.workspace / "bridge.yaml"
    path.write_text(yaml.safe_dump(site.data()), encoding="utf-8")
    path.chmod(0o600)
    with pytest.raises(ConfigError, match="重ならない"):
        load_bridge_config(path, {"T_BRIDGE": TOKEN})


# ---- request_id ----


async def test_same_request_id_runs_once_even_after_restart(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    server = await running.start(backend)
    client = site.client()
    ref, again = await asyncio.gather(start(client), start(client), return_exceptions=True)
    refs = [r for r in (ref, again) if isinstance(r, SessionRef)]
    assert refs  # 同時の再送の片方は「結果が不明」になりうるが、実行は 1 回
    assert ops(backend).count("start") == 1
    await client.send(refs[0], "x", request_id="s1")
    await client.send(refs[0], "x", request_id="s1")
    assert await start(client) == refs[0]
    await server.close()
    await running.start(backend)
    assert await start(client) == refs[0]
    await client.send(refs[0], "x", request_id="s1")
    assert ops(backend).count("start") == 1
    assert ops(backend).count("send") == 1
    # 同じ ID で中身が違えば、実行しない
    with pytest.raises(BackendError, match="bad_request"):
        await client.send(refs[0], "違う本文", request_id="s1")
    assert ops(backend).count("send") == 1


async def test_definite_failure_can_be_retried_but_unknown_cannot(
    client: BridgeBackend, backend: FakeBackend
) -> None:
    ref = await start(client)
    for error in (BackendOfflineError("x"), BackendError("x")):
        backend.fail_next("send", error)
        with pytest.raises(type(error)):
            await client.send(ref, "x", request_id=type(error).__name__)
        await client.send(ref, "x", request_id=type(error).__name__)
    for index, unknown in enumerate((OutcomeUnknownError("x"), RuntimeError("x"))):
        backend.fail_next("send", unknown)
        for _ in range(2):
            with pytest.raises(OutcomeUnknownError):
                await client.send(ref, "x", request_id=f"u{index}")
    assert len(backend.sent) == 2


class Slow(FakeBackend):
    def __init__(self) -> None:
        super().__init__(name="orca")
        self.gate = asyncio.Event()
        self.waiting = asyncio.Event()

    async def send(self, ref: SessionRef, text: str, *, request_id: str) -> None:
        self.waiting.set()
        await self.gate.wait()
        await super().send(ref, text, request_id=request_id)


async def test_slow_backend_is_unknown_and_not_cancelled(site: Site, running: Running) -> None:
    backend = Slow()
    await running.start(backend, server_args={"backend_timeout_sec": 0.05})
    client = site.client()
    ref = await start(client)
    with pytest.raises(OutcomeUnknownError):
        await client.send(ref, "x", request_id="s1")
    with pytest.raises(OutcomeUnknownError):
        await client.send(ref, "x", request_id="s1")  # 実行中は、もう一度実行しない
    backend.gate.set()
    await asyncio.sleep(0.05)
    assert len(backend.sent) == 1  # 待つのをやめても、実行は続いた
    await client.send(ref, "x", request_id="s1")
    assert len(backend.sent) == 1


async def test_crash_during_execution_is_not_rerun(site: Site, running: Running) -> None:
    backend = Slow()
    server = await running.start(backend)
    client = site.client()
    ref = await start(client)
    task = asyncio.create_task(client.send(ref, "x", request_id="s1"))
    await backend.waiting.wait()
    for running_task in list(server._running):
        running_task.cancel()  # 実行の途中で落ちた状態にする
    with pytest.raises(OutcomeUnknownError):
        await task
    await server.close()
    await running.start(backend)
    backend.gate.set()
    with pytest.raises(OutcomeUnknownError):
        await client.send(ref, "x", request_id="s1")
    assert backend.sent == []
    assert "stop" not in backend.called_ops()


async def test_closing_the_bridge_never_stops_external_work(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    server = await running.start(backend)
    await start(site.client())
    await server.close()
    assert "stop" not in backend.called_ops()
    assert not site.socket.exists()


# ---- 切れ方の分類(bot 側) ----


async def test_no_socket_is_offline(site: Site) -> None:
    with pytest.raises(BackendOfflineError):
        await start(site.client())


@pytest.mark.parametrize(
    "answer",
    [
        None,  # 読んだ後に切る
        b"",
        b'{"ok": true',  # 途中で切れる
        b"garbage\n",
        b'{"ok": false, "error": {"code": "new_code"}}\n',
        b'{"ok": true, "result": {"external_id": "bad id"}}\n',
        b'{"ok": true, "result": {}}\n',
        "slow",
        "huge",
    ],
)
async def test_failure_after_sending_is_unknown(site: Site, answer: Any) -> None:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        if answer == "slow":
            await asyncio.sleep(1)
        elif answer == "huge":
            writer.write(b"x" * (wire.MAX_RESPONSE_BYTES + 10) + b"\n")
        elif answer:
            writer.write(answer)
        writer.close()

    server = await asyncio.start_unix_server(serve, path=site.socket)
    try:
        with pytest.raises(OutcomeUnknownError):
            await start(site.client(timeout_sec=0.2))
    finally:
        server.close()


# ---- 理由コード ----


@pytest.mark.parametrize(
    "error",
    [
        BackendError("MARKER-TEXT", reason="trust_prompt"),
        BackendOfflineError("MARKER-TEXT", reason="orca_unavailable"),
        OutcomeUnknownError("MARKER-TEXT", reason="input_mismatch"),
        BackendError("MARKER-TEXT"),
    ],
)
async def test_reason_is_passed_on_and_logged_without_text(
    client: BridgeBackend,
    site: Site,
    backend: FakeBackend,
    caplog: pytest.LogCaptureFixture,
    error: BackendError,
) -> None:
    caplog.set_level("INFO")
    backend.fail_next("start", error)
    with pytest.raises(type(error)) as ei:
        await start(client)
    assert ei.value.reason == error.reason
    assert "MARKER" not in str(ei.value)
    text = caplog.text + (site.state_dir / "bridge.log").read_text("utf-8")
    assert f"reason={error.reason or '-'}" in text
    assert "MARKER" not in text


async def test_reasons_known_to_the_bridge(
    site: Site, running: Running, backend: FakeBackend, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    await running.start(backend, max_sessions=1)
    client = site.client()
    ref = await start(client)
    backend.add_event(SessionRef("orca", ref.external_id), "running")
    for operation, reason in (
        (lambda: start(client, "r2"), "session_limit"),
        (lambda: start(client, "r3", ws="other"), "unknown_workspace"),
        (lambda: site.client("z" * 40).capabilities(), "unauthorized"),
    ):
        with pytest.raises(BackendError) as ei:
            await operation()
        assert ei.value.reason == reason
        assert f"{reason} reason={reason}" in caplog.text


# ---- 手元のパスの置き換え ----


async def test_paths_are_replaced_in_everything_returned(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    home = site.root / "home"
    home.mkdir()
    await running.start(backend, server_args={"home": home})
    client = site.client()
    ref = await start(client)
    fake = SessionRef("orca", ref.external_id)
    ws = site.workspace
    text = f"{ws}/a.py と {home}/memo、{ws}-old と file://{ws}。"
    # 作業場所のキーが 2 つとも同じパスなので、先に書いたキーになる
    expected = f"tsumugi/a.py と ~/memo、{ws}-old と file://tsumugi。"
    prompt = PendingPrompt("q1", "question", text, (text,), complete=True)
    backend.add_event(fake, "waiting_input", message=text, prompt=prompt)
    backend.append_log(fake, text)

    (event,) = [e async for e in client.events(ref, after=None)]
    status = await client.status(ref)
    for found in (event, status):
        assert found.message == expected
        assert found.prompt is not None
        assert found.prompt.text == expected
        assert found.prompt.choices == (expected,)
    assert await client.read_log(ref, limit=1000) == expected
    assert await client.read_log(ref, limit=4) == expected[-4:]


async def test_paths_are_replaced_before_cutting(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    await running.start(backend)
    client = site.client()
    ref = await start(client)
    head = "x" * (wire.MAX_MESSAGE_CHARS - 5)
    backend.add_event(
        SessionRef("orca", ref.external_id), "idle", message=f"{head} {site.workspace}/a"
    )
    (event,) = [e async for e in client.events(ref, after=None)]
    assert event.message == f"{head} tsum"


# ---- 起動時の確認 ----


@pytest.mark.parametrize("mode", [0o755, 0o770, 0o751, 0o777])
async def test_open_socket_directory_is_refused(
    site: Site, running: Running, backend: FakeBackend, mode: int
) -> None:
    site.sock_dir.chmod(mode)
    with pytest.raises(ConfigError, match="権限が緩すぎます"):
        await running.start(backend)
    assert not site.socket.exists()


@pytest.mark.parametrize("mode", [0o750, 0o701])
async def test_open_state_directory_is_refused(
    site: Site, running: Running, backend: FakeBackend, mode: int
) -> None:
    site.state_dir.chmod(mode)
    with pytest.raises(ConfigError, match="権限が緩すぎます"):
        await running.start(backend)


async def test_wrong_group_symlink_and_missing_directory(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    with pytest.raises(ConfigError, match="所有グループ"):
        await running.start(backend, socket_gid=os.getgid() + 1)
    link = site.root / "link"
    link.symlink_to(site.sock_dir)
    with pytest.raises(ConfigError, match="ディレクトリではありません"):
        await running.start(backend, socket=str(link / "b.sock"))
    with pytest.raises(ConfigError, match="ディレクトリがありません"):
        await running.start(backend, socket=str(site.root / "none" / "b.sock"))
    with pytest.raises(ConfigError, match="長すぎ"):
        await running.start(backend, socket=str(site.sock_dir / ("x" * 120)))
    site.root.chmod(0o777)
    with pytest.raises(ConfigError, match="上の階層"):
        await running.start(backend)


async def test_socket_permissions_and_second_instance(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    await running.start(backend)
    info = site.socket.stat()
    assert info.st_mode & 0o777 == 0o660
    assert info.st_gid == os.getgid()
    with pytest.raises(ConfigError, match="すでに動いています"):
        await running.start(backend)
    # 状態のディレクトリが別でも、同じソケットは奪えない
    other = site.root / "state2"
    other.mkdir(mode=0o700)
    with pytest.raises(ConfigError, match="すでに動いています"):
        await running.start(backend, state_dir=str(other))
    assert await site.client().capabilities() == DEFAULT_CAPABILITIES


async def test_stale_socket_is_removed_but_other_files_are_not(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    stale = socket.socket(socket.AF_UNIX)
    stale.bind(str(site.socket))
    stale.close()
    server = await running.start(backend)
    await server.close()
    site.socket.write_text("大事なファイル", encoding="utf-8")
    with pytest.raises(ConfigError, match="ソケットでないもの"):
        await running.start(backend)
    assert site.socket.read_text("utf-8") == "大事なファイル"


async def test_live_socket_of_another_program_is_not_removed(
    site: Site, running: Running, backend: FakeBackend
) -> None:
    other = socket.socket(socket.AF_UNIX)
    other.bind(str(site.socket))
    other.listen()
    try:
        with pytest.raises(ConfigError, match="別の hub-bridge"):
            await running.start(backend)
        assert site.socket.exists()
    finally:
        other.close()


def write_config(site: Site, data: dict[str, Any], mode: int = 0o600) -> Path:
    path = site.root / "bridge.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    path.chmod(mode)
    return path


def test_load_config_takes_the_token_out_of_the_environment(site: Site) -> None:
    environ = {"T_BRIDGE": TOKEN, "OTHER": "1"}
    loaded = load_bridge_config(write_config(site, site.data()), environ)
    assert loaded.token == TOKEN.encode()
    assert environ == {"OTHER": "1"}
    assert TOKEN not in repr(loaded)


@pytest.mark.parametrize(
    ("changes", "environ", "mode", "message"),
    [
        ({}, {}, 0o600, "32 バイト以上"),
        ({}, {"T_BRIDGE": "short"}, 0o600, "32 バイト以上"),
        ({}, {"T_BRIDGE": TOKEN}, 0o666, "所有者以外が書けない"),
        ({"workspaces": {}}, {"T_BRIDGE": TOKEN}, 0o600, "workspaces"),
        ({"workspaces": {"a": "relative"}}, {"T_BRIDGE": TOKEN}, 0o600, "絶対パス"),
        ({"workspaces": {"../a": "/srv"}}, {"T_BRIDGE": TOKEN}, 0o600, "workspaces"),
        ({"workspaces": {"a": "/nonexistent-dir"}}, {"T_BRIDGE": TOKEN}, 0o600, "ありません"),
        ({"socket": "b.sock"}, {"T_BRIDGE": TOKEN}, 0o600, "絶対パス"),
        ({"command": "sh"}, {"T_BRIDGE": TOKEN}, 0o600, "command"),
    ],
)
def test_bad_config_is_refused(
    site: Site, changes: dict[str, Any], environ: dict[str, str], mode: int, message: str
) -> None:
    with pytest.raises(ConfigError, match=message):
        load_bridge_config(write_config(site, site.data(**changes), mode), environ)


def test_state_dir_must_be_outside_the_socket_directory(site: Site) -> None:
    with pytest.raises(ConfigError, match="外にしてください"):
        load_bridge_config(
            write_config(site, site.data(state_dir=str(site.sock_dir / "state"))),
            {"T_BRIDGE": TOKEN},
        )


def test_example_bridge_config_is_valid() -> None:
    path = Path(__file__).resolve().parents[2] / "configs" / "hub-bridge.example.yaml"
    config = BridgeConfig.model_validate(yaml.safe_load(path.read_text("utf-8")))
    assert config.socket_gid == 10001


def test_cli_refuses_without_a_backend(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "protect_process_memory", lambda: None)
    monkeypatch.setenv("T_BRIDGE", TOKEN)
    path = write_config(site, site.data())
    assert cli.main(["hub-bridge", "--config", str(path)]) == 1
    err = capsys.readouterr().err
    assert "orca の節がない" in err
    assert TOKEN not in err
    assert not site.socket.exists()
    monkeypatch.setenv("T_BRIDGE", "MARKER-SHORT")
    assert cli.main(["hub-bridge", "--config", str(path)]) == 1
    assert "MARKER" not in capsys.readouterr().err


def test_cli_runs_until_signalled(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "protect_process_memory", lambda: None)
    monkeypatch.setenv("T_BRIDGE", TOKEN)
    started: list[bool] = []

    def backend(config: BridgeConfig) -> FakeBackend:
        return FakeBackend(name="orca")

    async def run(loaded: LoadedBridgeConfig, fake: FakeBackend) -> int:
        server = BridgeServer(loaded, fake)
        stopping = asyncio.Event()
        task = asyncio.create_task(server.serve_until(stopping))
        await wait_for_socket(site)
        started.append(True)
        stopping.set()
        await task
        return 0

    monkeypatch.setattr(cli, "create_bridge_backend", backend)
    monkeypatch.setattr(cli, "run_bridge", run)
    assert cli.main(["hub-bridge", "--config", str(write_config(site, site.data()))]) == 0
    assert started == [True]


async def wait_for_socket(site: Site) -> None:
    async with asyncio.timeout(5):
        while not site.socket.exists():  # noqa: ASYNC110 - ファイルの出現はイベントにできない
            await asyncio.sleep(0.01)


async def test_run_bridge_stops_on_signal(site: Site, backend: FakeBackend) -> None:
    task = asyncio.create_task(run_bridge(site.loaded(), backend))
    await wait_for_socket(site)
    os.kill(os.getpid(), signal.SIGTERM)
    async with asyncio.timeout(5):
        assert await task == 0
    assert not site.socket.exists()


# ---- 事前確認のコマンド(hub-bridge --check / hub-check) ----


def make_orca_bins(site: Site) -> dict[str, Any]:
    bins = site.root / "bins"
    bins.mkdir(mode=0o700)
    orca_bin = bins / "orca"
    claude_bin = bins / "claude"
    for binary in (orca_bin, claude_bin):
        binary.write_text("#!/bin/sh\n", encoding="utf-8")
        binary.chmod(0o755)
    return {
        "cli": str(orca_bin),
        "claude": str(claude_bin),
        "model": "haiku",
        "worktree": f"path:{site.workspace}",
    }


def make_bot_config(site: Site, *, hub: dict[str, Any] | None) -> Path:
    data: dict[str, Any] = {
        "version": 1,
        "instance": {"name": "p", "profile": "personal", "data_dir": str(site.root / "bot-data")},
        "adapters": [{"type": "discord", "token_env": "T_DISCORD"}],
        "auth": {"admins": [{"id": "discord:0000000000000000003", "name": "me"}]},
        "llm": {
            "default_preset": "fast",
            "presets": {"fast": {"provider": "p", "model": "m"}},
            "providers": {"p": {"kind": "openai_compat", "base_url": "http://localhost:1/v1"}},
        },
        "audit": {"hmac_key_env": "T_HMAC"},
    }
    if hub is not None:
        data["hub"] = hub
    path = site.root / "bot.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    path.chmod(0o600)
    return path


@contextlib.contextmanager
def running_bridge_thread(site: Site, backend: FakeBackend | None = None) -> Iterator[FakeBackend]:
    fake = backend or FakeBackend(name="orca")
    ready = threading.Event()
    holder: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []
    errors: list[BaseException] = []

    def serve() -> None:
        async def run() -> None:
            stopping = asyncio.Event()
            holder.append((asyncio.get_running_loop(), stopping))
            server = BridgeServer(site.loaded(), fake)
            try:
                await server.start()
            except BaseException as exc:
                errors.append(exc)
                ready.set()
                return
            ready.set()
            try:
                await stopping.wait()
            finally:
                await server.close()

        asyncio.run(run())

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert ready.wait(timeout=5)
    if errors:
        thread.join(timeout=5)
        raise errors[0]
    try:
        yield fake
    finally:
        loop, stopping = holder[0]
        loop.call_soon_threadsafe(stopping.set)
        thread.join(timeout=5)


def test_bridge_check_succeeds_without_creating_files(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_token = "MARKER-CHECK-TOKEN-" + "t" * 24
    monkeypatch.setattr(cli, "protect_process_memory", lambda: None)
    monkeypatch.setenv("T_BRIDGE", secret_token)
    path = write_config(site, site.data(orca=make_orca_bins(site)))
    assert cli.main(["hub-bridge", "--config", str(path), "--check"]) == 0
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "ブリッジの設定と権限: OK" in captured.out
    assert captured.err == ""
    assert str(site.root) not in combined
    assert secret_token not in combined
    assert "MARKER-CHECK-TOKEN" not in combined
    assert list(site.sock_dir.iterdir()) == []
    assert list(site.state_dir.iterdir()) == []


def test_bridge_check_reports_errors_without_paths_tokens_or_files(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    secret_token = "MARKER-CHECK-TOKEN-" + "t" * 24
    monkeypatch.setattr(cli, "protect_process_memory", lambda: None)
    orca = make_orca_bins(site)

    def check(data: dict[str, Any], expected: str) -> None:
        monkeypatch.setenv("T_BRIDGE", secret_token)
        path = write_config(site, data)
        assert cli.main(["hub-bridge", "--config", str(path), "--check"]) == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert captured.out == ""
        assert captured.err.startswith("エラー:")
        assert expected in captured.err
        assert str(site.root) not in combined
        assert secret_token not in combined
        assert "MARKER-CHECK-TOKEN" not in combined
        assert list(site.sock_dir.iterdir()) == []
        assert list(site.state_dir.iterdir()) == []

    # orca の節がない
    check(site.data(), "orca")

    # ディレクトリの権限の誤り
    site.sock_dir.chmod(0o755)
    check(site.data(orca=orca), "権限が緩すぎます")
    site.sock_dir.chmod(0o750)

    site.state_dir.chmod(0o750)
    check(site.data(orca=orca), "権限が緩すぎます")
    site.state_dir.chmod(0o700)

    # 実行する利用者が socket_gid のグループに属していない
    with monkeypatch.context() as mp:
        mp.setattr(os, "getegid", lambda: os.getgid() + 1)
        mp.setattr(os, "getgroups", lambda: [])
        check(site.data(orca=orca), "socket_gid")

    # 実行ファイルがない、実行権限がない、ディレクトリである
    check(site.data(orca={**orca, "cli": str(site.root / "missing-orca")}), "orca.cli")
    non_exec = site.root / "noexec"
    non_exec.write_text("x", encoding="utf-8")
    non_exec.chmod(0o644)
    check(site.data(orca={**orca, "claude": str(non_exec)}), "orca.claude")
    check(site.data(orca={**orca, "cli": str(site.workspace)}), "orca.cli")


def test_hub_check_cli(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail_adapters(*args: Any) -> Any:
        raise AssertionError("hub-check ではアダプタを作らない")

    monkeypatch.setenv("T_DISCORD", "d" * 24)
    monkeypatch.setenv("T_HMAC", "h" * 32)
    monkeypatch.setattr(cli, "create_adapters", fail_adapters)
    hub_cfg = {
        "enabled": True,
        "bridge": {"socket": str(site.socket), "token_env": "T_BRIDGE"},
        "workspaces": ["tsumugi"],
    }

    # hub が無効
    disabled_cfg = make_bot_config(site, hub=None)
    assert cli.main(["hub-check", "--config", str(disabled_cfg)]) == 1
    captured = capsys.readouterr()
    assert "hub" in captured.err
    assert str(site.root) not in captured.out + captured.err
    assert not (site.root / "bot-data").exists()

    # 接続できない(ブリッジが動いていない)
    monkeypatch.setenv("T_BRIDGE", TOKEN)
    enabled_cfg = make_bot_config(site, hub=hub_cfg)
    assert cli.main(["hub-check", "--config", str(enabled_cfg)]) == 1
    captured = capsys.readouterr()
    assert "ブリッジへの接続: 失敗" in captured.err
    assert str(site.root) not in captured.out + captured.err
    assert TOKEN not in captured.out + captured.err
    assert not (site.root / "bot-data").exists()

    # 成功(DB を作らず、DataDirLock が取られていても動く)
    with running_bridge_thread(site) as fake:
        assert cli.main(["hub-check", "--config", str(enabled_cfg)]) == 0
        captured = capsys.readouterr()
        assert "ブリッジへの接続: OK" in captured.out
        assert str(site.root) not in captured.out + captured.err
        assert TOKEN not in captured.out + captured.err
        assert not (site.root / "bot-data").exists()
        assert fake.called_ops() == ["capabilities"]

        with DataDirLock(site.root / "bot-data"):
            assert cli.main(["hub-check", "--config", str(enabled_cfg)]) == 0
            assert "ブリッジへの接続: OK" in capsys.readouterr().out

        # トークン違い(unauthorized)
        wrong_token = "MARKER-WRONG-TOKEN-" + "w" * 24
        monkeypatch.setenv("T_BRIDGE", wrong_token)
        assert cli.main(["hub-check", "--config", str(enabled_cfg)]) == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "ブリッジへの接続: 失敗" in captured.err
        assert "unauthorized" in captured.err
        assert str(site.root) not in combined
        assert TOKEN not in combined
        assert wrong_token not in combined
        assert "MARKER-WRONG-TOKEN" not in combined

        # ブリッジ側の接続先が応答しない(offline)
        monkeypatch.setenv("T_BRIDGE", TOKEN)
        fake.fail_next("capabilities", RuntimeError("MARKER-BACKEND-DOWN"))
        assert cli.main(["hub-check", "--config", str(enabled_cfg)]) == 1
        captured = capsys.readouterr()
        combined = captured.out + captured.err
        assert "ブリッジへの接続: 失敗" in captured.err
        assert "offline" in captured.err
        assert "MARKER-BACKEND-DOWN" not in combined
        assert str(site.root) not in combined
        assert TOKEN not in combined
