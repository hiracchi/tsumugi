"""Orca の接続先。CLI は偽物を使う(CI では本物の Orca を使わない)。フックは本物の書き出しを使う。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import io
import json
import os
import shlex
import sqlite3
import sys
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tsumugi import cli
from tsumugi.backends import orca_hook
from tsumugi.backends.bridge_client import BridgeBackend
from tsumugi.backends.bridge_config import BridgeConfig, LoadedBridgeConfig
from tsumugi.backends.bridge_server import BridgeServer
from tsumugi.backends.orca_backend import OrcaBackend, OrcaSettings
from tsumugi.backends.orca_cli import (
    OrcaCli,
    OrcaError,
    OrcaUnavailableError,
    OrcaUnclearError,
    child_environment,
)
from tsumugi.core.hub import (
    BackendError,
    BackendOfflineError,
    OutcomeUnknownError,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
)

TOKEN = "t" * 40
INSTRUCTION = "テストを実行して\n結果を教えて"


def pasted(text: str, open_id: str = "018b", close_id: str = "018b") -> str:
    """Claude Code が長めの貼り付けを受け取るときの形。"""
    return f'\n\n<pasted_content id="{open_id}">\n{text}\n</pasted_content id="{close_id}">\n'


@dataclass
class Terminal:
    handle: str
    title: str
    command: str
    connected: bool = True
    sent: list[str] = field(default_factory=list)


class FakeOrca:
    """Orca の CLI と、端末の中の Claude Code を真似る。"""

    def __init__(self, home: Path | None = None) -> None:
        self.fake_home_dir = home
        self.terminals: dict[str, Terminal] = {}
        self.calls: list[list[str]] = []
        self.failures: dict[str, list[Exception]] = {}
        self.ready = True  # False は、信頼の確認の画面のまま
        self.submits = True
        self.submitted_text: str | None = None  # 途中で確定した場合の、受け取った内容
        self.close_works = True
        self.screen: list[str] = []  # `terminal read --screen` で返す画面
        self.read_result: dict[str, Any] | None = None
        self.wrap = False  # True は、長めの貼り付けの形で受け取る

    def fail(self, operation: str, error: Exception) -> None:
        self.failures.setdefault(operation, []).append(error)

    @staticmethod
    def options(args: list[str]) -> dict[str, str]:
        found: dict[str, str] = {}
        for index, value in enumerate(args):
            if value.startswith("--text="):
                found["--text"] = value.removeprefix("--text=")
            elif value.startswith("--") and index + 1 < len(args):
                found[value] = args[index + 1]
        return found

    def settings_path(self, terminal: Terminal) -> Path:
        words = shlex.split(terminal.command)
        return Path(words[words.index("--settings") + 1])

    def session_id(self, terminal: Terminal) -> str:
        words = shlex.split(terminal.command)
        return words[words.index("--session-id") + 1]

    def transcript_path(self, terminal: Terminal, project: str = "tsumugi") -> Path:
        assert self.fake_home_dir is not None
        return (
            self.fake_home_dir
            / ".claude"
            / "projects"
            / project
            / f"{self.session_id(terminal)}.jsonl"
        )

    def write_transcript(
        self,
        terminal: Terminal,
        lines: list[str],
        *,
        path: Path | None = None,
    ) -> Path:
        target = self.transcript_path(terminal) if path is None else path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return target

    def hook(self, terminal: Terminal, event: str, **data: Any) -> None:
        """端末の中の Claude Code がフックを呼んだことにする(書き出しは本物)。"""
        settings = json.loads(self.settings_path(terminal).read_text("utf-8"))
        command = settings["hooks"][event][0]["hooks"][0]
        key_file, spool = command["args"][-2:]
        if self.fake_home_dir is not None and "transcript_path" not in data:
            data["transcript_path"] = str(self.transcript_path(terminal))
        elif "transcript_path" in data and data["transcript_path"] is None:
            del data["transcript_path"]
        payload = {"hook_event_name": event, "session_id": self.session_id(terminal), **data}
        if event != "SessionStart":
            payload.setdefault("permission_mode", "default")
        orca_hook.write_record(Path(key_file).read_bytes(), spool, orca_hook.build_record(payload))

    def confirm(
        self,
        terminal: Terminal,
        tool_name: str,
        tool_input: dict[str, Any],
        tool_use_id: str = "toolu_AAA",
        **data: Any,
    ) -> None:
        """実機と同じく、ID を持つ PreToolUse の後で、ID のない PermissionRequest を呼ぶ。"""
        call = {"tool_name": tool_name, "tool_input": tool_input, **data}
        self.hook(terminal, "PreToolUse", tool_use_id=tool_use_id, **call)
        self.hook(terminal, "PermissionRequest", **call)

    async def __call__(self, args: list[str]) -> dict[str, Any]:
        self.calls.append(args)
        operation = args[1]
        queued = self.failures.get(operation)
        if queued:
            raise queued.pop(0)
        options = self.options(args)
        if operation == "create":
            handle = f"term_{uuid.uuid4()}"
            terminal = Terminal(handle, options["--title"], options["--command"])
            self.terminals[handle] = terminal
            if self.ready:
                self.hook(terminal, "SessionStart")
            return {"terminal": {"handle": handle}}
        if operation == "list":
            return {
                "terminals": [
                    {"handle": t.handle, "title": t.title}
                    for t in self.terminals.values()
                    if t.connected
                ]
            }
        terminal_ = self.terminals.get(options["--terminal"])
        if terminal_ is None:
            raise OrcaError("terminal_handle_stale")
        if operation == "show":
            return {"terminal": {"connected": terminal_.connected}}
        if operation == "read":
            assert "--screen" in args
            if self.read_result is not None:
                return self.read_result
            return {"terminal": {"tail": self.screen}}
        if operation == "send":
            text = options["--text"]
            terminal_.sent.append(text)
            if self.submits:
                received = text if self.submitted_text is None else self.submitted_text
                self.hook(
                    terminal_,
                    "UserPromptSubmit",
                    prompt=pasted(received) if self.wrap else received,
                )
            return {"send": {"accepted": True}}
        if operation == "close":
            if not terminal_.connected:
                raise OrcaError("terminal_handle_stale")
            if self.close_works:
                terminal_.connected = False
            return {"close": {}}
        raise AssertionError(args)

    @property
    def only(self) -> Terminal:
        (terminal,) = self.terminals.values()
        return terminal


class Site:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.fake_home_dir = root / "home"
        self.workspace = root / "ws with space"
        self.state = root / "state"
        self.sock_dir = root / "s"
        self.fake_home_dir.mkdir(mode=0o700)
        self.workspace.mkdir()
        self.state.mkdir(mode=0o700)
        self.sock_dir.mkdir(mode=0o750)
        self.orca = FakeOrca(self.fake_home_dir)

    def settings(self) -> OrcaSettings:
        return OrcaSettings(
            cli=self.root / "orca",
            claude=self.root / "claude",
            model="haiku",
            worktree="path:/srv/worktree",
            workspaces={"tsumugi": self.workspace},
            state_dir=self.state,
            protected_paths=(self.root / "secret.env", self.sock_dir),
            home=self.fake_home_dir,
        )

    def backend(self, **kw: Any) -> OrcaBackend:
        kw.setdefault("ready_timeout_sec", 0.1)
        kw.setdefault("submit_timeout_sec", 0.1)
        kw.setdefault("poll_sec", 0.005)
        return OrcaBackend(self.settings(), runner=self.orca, **kw)


@pytest.fixture
def site() -> Iterator[Site]:
    with tempfile.TemporaryDirectory(prefix="oc-") as root:
        yield Site(Path(root))


@pytest.fixture
def backend(site: Site) -> Iterator[OrcaBackend]:
    value = site.backend()
    yield value
    value.close()


async def start(backend: OrcaBackend, request_id: str = "r1") -> SessionRef:
    return await backend.start(
        workspace_key="tsumugi", agent=None, instruction=INSTRUCTION, request_id=request_id
    )


async def events(backend: OrcaBackend, ref: SessionRef, after: str | None = None) -> list[Any]:
    return [e async for e in backend.events(ref, after=after)]


# ---- 起動の固定値 ----


async def test_start_launches_a_fixed_command(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    words = shlex.split(terminal.command)
    assert words[:5] == ["cd", "--", str(site.workspace), "&&", "exec"]
    assert words[5] == str(site.root / "claude")
    for flag, value in (("--permission-mode", "default"), ("--model", "haiku")):
        assert words[words.index(flag) + 1] == value
    assert words[words.index("--setting-sources") + 1] == ""
    for flag in ("--strict-mcp-config", "--disable-slash-commands"):
        assert flag in words
    assert not any("dangerously" in w or "bypass" in w or w == "auto" for w in words)
    assert INSTRUCTION not in terminal.command  # 指示は、コマンドに入れない
    assert terminal.sent == [INSTRUCTION]
    create = site.orca.calls[0]
    assert create[create.index("--worktree") + 1] == "path:/srv/worktree"
    assert terminal.title == "hub-r1"
    assert ref.external_id.startswith("oc-")
    assert (await backend.status(ref)).state == "running"


async def test_settings_document(site: Site, backend: OrcaBackend) -> None:
    await start(backend)
    path = site.orca.settings_path(site.orca.only)
    assert path.stat().st_mode & 0o077 == 0
    settings = json.loads(path.read_text("utf-8"))
    deny = settings["permissions"]["deny"]
    for protected in (site.state, site.root / "secret.env", site.sock_dir):
        for rule in (f"Read(/{protected})", f"Edit(/{protected}/**)"):
            assert rule in deny
    assert "allow" not in settings["permissions"]
    interpreter = Path(sys.prefix).resolve()
    assert f"Edit(/{interpreter}/**)" in deny
    assert f"Read(/{interpreter}/**)" not in deny
    assert str(interpreter) in settings["sandbox"]["filesystem"]["denyWrite"]
    assert settings["permissions"]["disableBypassPermissionsMode"] == "disable"
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["autoAllowBashIfSandboxed"] is False
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["network"]["allowAllUnixSockets"] is False
    assert str(site.state) in sandbox["filesystem"]["denyRead"]
    assert str(site.state) in sandbox["filesystem"]["denyWrite"]
    hook = settings["hooks"]["Stop"][0]["hooks"][0]
    assert hook["command"] == sys.executable
    assert hook["args"][0] == "-I"
    # 全部の道具が対象(matcher なし)。同じスクリプトで、許可の判断はしない
    assert settings["hooks"]["PreToolUse"] == [{"hooks": [hook]}]


def test_protected_paths_with_pattern_characters_are_refused(site: Site) -> None:
    settings = site.settings()
    broken = OrcaSettings(**{**settings.__dict__, "protected_paths": (site.root / "a*b",)})
    with pytest.raises(ValueError, match="使えない文字"):
        OrcaBackend(broken, runner=site.orca)


# ---- 開始の失敗 ----


async def test_trust_dialog_means_nothing_started(site: Site, backend: OrcaBackend) -> None:
    site.orca.ready = False
    with pytest.raises(BackendError, match="not_ready") as ei:
        await start(backend)
    assert not isinstance(ei.value, OutcomeUnknownError)
    assert site.orca.only.connected is False
    assert site.orca.only.sent == []  # 確認の画面に、文字を送らない
    assert await backend.started_sessions() == []
    assert list((site.state / "orca" / "sessions").iterdir()) == []


async def test_instruction_not_submitted(site: Site, backend: OrcaBackend) -> None:
    site.orca.submits = False
    with pytest.raises(BackendError, match="not_submitted"):
        await start(backend)
    assert site.orca.only.connected is False


async def test_instruction_split_on_the_way(site: Site, backend: OrcaBackend) -> None:
    site.orca.submitted_text = "テストを実行して"  # 改行で確定してしまった
    with pytest.raises(BackendError, match="input_mismatch") as ei:
        await start(backend)
    assert ei.value.reason == "input_mismatch"
    assert site.orca.only.connected is False


# ---- 包まれた指示 ----


async def test_pasted_instruction_is_accepted(site: Site, backend: OrcaBackend) -> None:
    site.orca.wrap = True
    ref = await start(backend)
    assert (await backend.status(ref)).state == "running"
    site.orca.hook(site.orca.only, "Stop")
    await backend.send(ref, "次の指示\n2 行目", request_id="s1")
    assert (await backend.status(ref)).state == "running"
    assert site.orca.only.connected is True


NOT_THE_SAME = [
    "前の文" + pasted(INSTRUCTION),
    pasted(INSTRUCTION) + "後の文",
    " " + pasted(INSTRUCTION),
    pasted(INSTRUCTION, close_id="ffff"),
    pasted(INSTRUCTION) + pasted(INSTRUCTION),
    pasted(INSTRUCTION + '\n</pasted_content id="ffff">'),
    pasted('<pasted_content id="ffff">\n' + INSTRUCTION),
    pasted("テストを実行して"),
    "テストを実行して\n" + pasted("結果を教えて"),
    pasted("テストを実行して") + "結果を教えて",
    pasted(INSTRUCTION + "。"),
]


@pytest.mark.parametrize("received", NOT_THE_SAME)
async def test_other_wrapped_forms_are_refused_at_start(
    site: Site, backend: OrcaBackend, received: str
) -> None:
    site.orca.submitted_text = received
    with pytest.raises(BackendError, match="input_mismatch"):
        await start(backend)
    assert site.orca.only.connected is False


@pytest.mark.parametrize("received", NOT_THE_SAME)
async def test_other_wrapped_forms_stop_the_session(
    site: Site, backend: OrcaBackend, received: str
) -> None:
    ref = await start(backend)
    site.orca.hook(site.orca.only, "Stop")
    site.orca.submitted_text = received
    with pytest.raises(OutcomeUnknownError) as ei:
        await backend.send(ref, INSTRUCTION, request_id="s1")
    assert ei.value.reason == "input_mismatch"
    assert site.orca.only.connected is False


def test_wrapper_is_matched_as_a_whole() -> None:
    assert orca_hook.unwrap_pasted(pasted("a\nb")) == "a\nb"
    crlf = pasted("a").replace("\n", "\r\n")
    assert orca_hook.unwrap_pasted(crlf) == "a"
    assert orca_hook.unwrap_pasted("a") is None
    assert orca_hook.unwrap_pasted('<pasted_content id="1">a</pasted_content id="1">') is None


# ---- 理由コード ----


async def test_trust_prompt_is_recognized_without_keeping_the_screen(
    site: Site, backend: OrcaBackend, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    site.orca.ready = False
    site.orca.screen = ["MARKER-SCREEN", " Trust this folder?"]
    with pytest.raises(BackendError) as ei:
        await start(backend)
    assert ei.value.reason == "trust_prompt"
    assert "MARKER" not in caplog.text + str(ei.value)
    operations = [c[1] for c in site.orca.calls]
    assert operations.index("read") < operations.index("close")


async def test_unreadable_screen_is_only_not_ready(site: Site, backend: OrcaBackend) -> None:
    site.orca.ready = False
    site.orca.fail("read", OrcaError("x"))
    with pytest.raises(BackendError) as ei:
        await start(backend)
    assert ei.value.reason == "not_ready"


# ---- シェル ----


@pytest.mark.parametrize("allow", [False, True])
async def test_shell_tools(site: Site, allow: bool) -> None:
    settings = OrcaSettings(**{**site.settings().__dict__, "allow_shell": allow})
    backend = OrcaBackend(settings, runner=site.orca, poll_sec=0.005)
    await start(backend)
    words = shlex.split(site.orca.only.command)
    document = json.loads(site.orca.settings_path(site.orca.only).read_text("utf-8"))
    deny = document["permissions"]["deny"]
    assert ("--disallowedTools=Bash,Monitor" in words) is not allow
    assert ("Bash" in deny) is not allow
    assert ("Monitor" in deny) is not allow
    assert document["sandbox"]["enabled"] is True
    backend.close()


@pytest.mark.parametrize(
    "changes", [{"allow_shell": "false"}, {"allow_shell": 1}, {"allow_shel": True}]
)
def test_shell_setting_is_strict(site: Site, changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="allow_shel"):
        BridgeConfig.model_validate(orca_config(site, **changes))


@pytest.mark.parametrize(("changes", "allow"), [({}, False), ({"allow_shell": True}, True)])
def test_shell_setting_reaches_the_backend(
    site: Site, changes: dict[str, Any], allow: bool
) -> None:
    backend = cli.create_bridge_backend(BridgeConfig.model_validate(orca_config(site, **changes)))
    assert isinstance(backend, OrcaBackend)
    assert backend._s.allow_shell is allow
    backend.close()


async def test_close_failure_after_failed_start_is_unknown(
    site: Site, backend: OrcaBackend
) -> None:
    site.orca.ready = False
    site.orca.close_works = False
    with pytest.raises(OutcomeUnknownError):
        await start(backend)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OrcaUnavailableError("x"), BackendOfflineError),
        (OrcaError("worktree_not_found"), BackendError),
        (OrcaUnclearError("timeout"), OutcomeUnknownError),
    ],
)
async def test_create_failures(
    site: Site, backend: OrcaBackend, error: Exception, expected: type[Exception]
) -> None:
    site.orca.fail("create", error)
    with pytest.raises(expected):
        await start(backend)


@pytest.mark.parametrize("result", [{}, {"terminal": {}}, {"terminal": {"handle": "x; rm"}}])
async def test_create_with_unexpected_output(
    site: Site, backend: OrcaBackend, result: dict[str, Any]
) -> None:
    async def odd(args: list[str]) -> dict[str, Any]:
        return result

    backend._run = odd
    with pytest.raises(OutcomeUnknownError):
        await start(backend)


async def test_unknown_create_is_found_later_by_title(site: Site) -> None:
    first = site.backend()

    async def create_then_lose(args: list[str]) -> dict[str, Any]:
        result = await site.orca(args)
        if args[1] == "create":
            raise OrcaUnclearError("timeout")
        return result

    first._run = create_then_lose
    with pytest.raises(OutcomeUnknownError):
        await start(first)
    first.close()
    second = site.backend()
    ((external_id, workspace),) = await second.started_sessions()
    assert workspace == "tsumugi"
    await second.stop(SessionRef("orca", external_id))
    assert site.orca.only.connected is False
    assert await second.started_sessions() == []
    second.close()


async def test_look_alike_titles_are_not_adopted(site: Site) -> None:
    backend = site.backend()

    async def lose_handle(args: list[str]) -> dict[str, Any]:
        if args[1] == "create":
            raise OrcaUnclearError("timeout")
        return await site.orca(args)

    backend._run = lose_handle
    with pytest.raises(OutcomeUnknownError):
        await start(backend)
    other = f"term_{uuid.uuid4()}"
    site.orca.terminals[other] = Terminal(other, "別の作業 hub-r1", "sh")
    assert await backend.started_sessions() == []
    assert site.orca.terminals[other].connected is True
    assert not any(c[1] == "close" for c in site.orca.calls)
    backend.close()


async def test_same_request_id_and_bad_arguments(backend: OrcaBackend) -> None:
    await start(backend)
    with pytest.raises(BackendError, match="すでに"):
        await start(backend)
    for workspace, agent in (("other", None), ("tsumugi", "codex")):
        with pytest.raises(BackendError):
            await backend.start(
                workspace_key=workspace, agent=agent, instruction="x", request_id="r2"
            )


# ---- 状態と返事 ----


async def test_reply_waiting_and_resolution(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    site.orca.hook(terminal, "PermissionRequest", tool_name="Bash")
    waiting = (await events(backend, ref))[-1]
    assert waiting.state == "waiting_approval"
    assert waiting.prompt is not None
    assert (waiting.prompt.kind, waiting.prompt.text, waiting.prompt.complete) == (
        "approval",
        "Bash",
        False,
    )
    with pytest.raises(BackendError, match="指示待ちではありません"):
        await backend.send(ref, "はい", request_id="s0")
    assert terminal.sent == [INSTRUCTION]  # 承認の画面に、文字を送らない
    site.orca.hook(terminal, "PostToolUse", tool_name="Bash")
    site.orca.hook(terminal, "PermissionRequest", tool_name="AskUserQuestion")
    asked = (await events(backend, ref, waiting.cursor))[-1]
    assert asked.state == "waiting_input"
    assert asked.prompt is not None
    assert asked.prompt.kind == "question"
    site.orca.hook(terminal, "Stop", last_assistant_message="長" * 5000)
    done = (await events(backend, ref, asked.cursor))[-1]
    assert done.state == "idle"
    assert done.message == "長" * 5000
    # 取り込み済みの分は、本文ごと消える
    assert await events(backend, ref, done.cursor) == []
    assert backend._db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    await backend.send(ref, "次の指示", request_id="s1")
    assert terminal.sent[-1] == "次の指示"
    assert (await backend.status(ref)).state == "running"


async def test_unknown_cursor(backend: OrcaBackend) -> None:
    ref = await start(backend)
    for cursor in ("abc", "999999999999"):
        with pytest.raises(BackendError, match="cursor"):
            await events(backend, ref, cursor)


@pytest.mark.parametrize("mode", ["bypassPermissions", "acceptEdits", "auto", "plan"])
async def test_other_permission_mode_stops_the_session(
    site: Site, backend: OrcaBackend, mode: str
) -> None:
    ref = await start(backend)
    site.orca.hook(site.orca.only, "Stop", permission_mode=mode, last_assistant_message="完了")
    assert (await backend.status(ref)).state == "failed"
    assert site.orca.only.connected is False
    assert all(e.message is None for e in await events(backend, ref))


async def test_silent_termination_and_own_stop(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    site.orca.only.connected = False
    assert (await backend.status(ref)).state == "failed"
    other = await start(backend, "r2")
    await backend.stop(other)
    assert (await backend.status(other)).state == "stopped"
    await backend.stop(other)  # 2 回目は何もしない
    closes = [c for c in site.orca.calls if c[1] == "close"]
    assert len(closes) == 1


async def test_last_hook_before_exit_is_kept(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    site.orca.hook(site.orca.only, "Stop", last_assistant_message="最後の返事")
    site.orca.hook(site.orca.only, "SessionEnd", reason="other")
    site.orca.only.connected = False
    result = await events(backend, ref)
    assert [e.state for e in result][-2:] == ["idle", "failed"]
    assert result[-2].message == "最後の返事"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OrcaUnavailableError("x"), BackendOfflineError),
        (OrcaUnclearError("timeout"), OutcomeUnknownError),
        (OrcaError("agent_prompt_blocked"), BackendError),
    ],
)
async def test_send_failures(
    site: Site, backend: OrcaBackend, error: Exception, expected: type[Exception]
) -> None:
    ref = await start(backend)
    site.orca.hook(site.orca.only, "Stop", last_assistant_message="x")
    site.orca.fail("send", error)
    with pytest.raises(expected):
        await backend.send(ref, "次", request_id="s1")


async def test_send_unconfirmed_and_split(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    site.orca.hook(site.orca.only, "Stop")
    site.orca.submits = False
    with pytest.raises(OutcomeUnknownError):
        await backend.send(ref, "次", request_id="s1")
    assert site.orca.only.connected is True
    site.orca.submits = True
    site.orca.submitted_text = "違う内容"
    with pytest.raises(OutcomeUnknownError):
        await backend.send(ref, "次", request_id="s2")
    assert site.orca.only.connected is False
    assert (await backend.status(ref)).state == "failed"


async def test_stop_failures(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    site.orca.fail("close", OrcaError("x"))
    with pytest.raises(OutcomeUnknownError):
        await backend.stop(ref)
    site.orca.close_works = False
    with pytest.raises(OutcomeUnknownError):
        await backend.stop(ref)
    site.orca.close_works = True
    site.orca.fail("close", OrcaUnavailableError("x"))
    site.orca.fail("show", OrcaUnavailableError("x"))
    with pytest.raises(BackendOfflineError):
        await backend.stop(ref)
    await backend.stop(ref)
    assert (await backend.status(ref)).state == "stopped"


@pytest.mark.parametrize(
    "error", [OrcaUnavailableError("x"), OrcaUnclearError("timeout"), OrcaError("x")]
)
async def test_unreadable_terminal_is_not_reported_as_ended(
    site: Site, backend: OrcaBackend, error: Exception
) -> None:
    ref = await start(backend)
    site.orca.fail("show", error)
    with pytest.raises(BackendError):
        await backend.status(ref)
    assert (await backend.status(ref)).state == "running"


async def test_unsupported_and_foreign_sessions(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    capabilities = await backend.capabilities()
    assert (capabilities.approval, capabilities.log, capabilities.resume) == ("none", False, False)
    for operation in (
        lambda: backend.decide(ref, "p-1", allow=True),
        lambda: backend.decide(ref, "p-1", allow=False),
        lambda: backend.answer(ref, "p-1", "x"),
        lambda: backend.interrupt(ref),
        lambda: backend.resume(ref, request_id="x"),
        lambda: backend.read_log(ref, limit=10),
    ):
        with pytest.raises(UnsupportedOperationError):
            await operation()
    calls = len(site.orca.calls)
    for foreign in (
        SessionRef("orca", "term_00000000-0000-0000-0000-000000000000"),
        SessionRef("orca", "oc-" + "0" * 32),
        SessionRef("orca", "../x"),
        SessionRef("fake", ref.external_id),
    ):
        with pytest.raises(UnknownSessionError):
            await backend.stop(foreign)
        with pytest.raises(UnknownSessionError):
            await backend.send(foreign, "x", request_id="s")
    assert len(site.orca.calls) == calls


# ---- フックの偽装 ----


def forge(spool: Path, name: str, key: bytes, record: dict[str, Any]) -> None:
    payload = json.dumps(record)
    mac = hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
    (spool / name).write_text(json.dumps({"p": payload, "m": mac}), encoding="utf-8")


async def test_forged_hooks_are_ignored(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    other = await start(backend, "r2")
    sessions = site.state / "orca" / "sessions"
    spool = site.state / "orca" / "spool" / ref.external_id
    key = (sessions / f"{ref.external_id}.key").read_bytes()
    other_key = (sessions / f"{other.external_id}.key").read_bytes()
    terminals = list(site.orca.terminals.values())
    claude_id = site.orca.session_id(terminals[0])
    other_id = site.orca.session_id(terminals[1])
    stop = {"hook_event_name": "Stop", "session_id": claude_id, "message": "偽の返事"}
    forge(spool, "00000000000000000001-1.json", b"x" * 32, stop)  # 鍵が違う
    forge(spool, "00000000000000000002-1.json", other_key, stop)  # ほかのセッションの鍵
    forge(spool, "00000000000000000003-1.json", key, {**stop, "session_id": other_id})
    forge(spool, "00000000000000000004-1.json", key, {**stop, "message": ["x"]})
    (spool / "00000000000000000005-1.json").write_text("壊れた内容", encoding="utf-8")
    (spool / "00000000000000000006-1.json").write_text("x" * 3_000_000, encoding="utf-8")
    target = site.root / "outside.json"
    forge(site.root, "outside.json", key, stop)
    (spool / "00000000000000000007-1.json").symlink_to(target)
    forge(spool, "not-a-spool-name.json", key, stop)
    result = await events(backend, ref)
    assert all(e.message is None for e in result)
    assert (await backend.status(ref)).state == "running"
    assert [p.name for p in spool.iterdir()] == ["not-a-spool-name.json"]
    assert target.exists()


def test_hook_script_writes_only_digests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    key_file = tmp_path / "key"
    key_file.write_bytes(b"k" * 32)
    spool = tmp_path / "spool"
    spool.mkdir()

    def run(data: str) -> int:
        stream = io.TextIOWrapper(io.BytesIO(data.encode()), encoding="utf-8")
        monkeypatch.setattr(sys, "stdin", stream)
        return orca_hook.main([str(key_file), str(spool)])

    payload = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": "s",
        "prompt": "MARKER-PROMPT",
        "tool_input": {"command": "MARKER-COMMAND"},
        "permission_mode": "default",
    }
    assert run(json.dumps(payload)) == 0
    (written,) = spool.iterdir()
    text = written.read_text("utf-8")
    assert "MARKER" not in text
    assert written.stat().st_mode & 0o077 == 0
    assert run("not json") == 0
    assert run("[]") == 0
    assert orca_hook.main(["only-one"]) == 0
    assert len(list(spool.iterdir())) == 1
    assert capsys.readouterr() == ("", "")

    # PreToolUse でも何も出力せず 0 で終わり、呼び出しの ID を残す
    before = set(spool.iterdir())
    pre_tool_use = {**payload, "hook_event_name": "PreToolUse", "tool_use_id": "toolu_AAA"}
    assert run(json.dumps(pre_tool_use)) == 0
    assert capsys.readouterr() == ("", "")
    (added,) = set(spool.iterdir()) - before
    record = json.loads(json.loads(added.read_text("utf-8"))["p"])
    assert record["tool_use_id"] == "toolu_AAA"
    assert "MARKER" not in added.read_text("utf-8")


# ---- CLI の呼び出し ----


def fake_cli(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "orca"
    path.write_text(f"#!{sys.executable}\nimport json, os, sys, time\n{body}\n", encoding="utf-8")
    path.chmod(0o700)
    return path


async def test_cli_passes_arguments_without_a_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("T_BRIDGE_TOKEN", "MARKER-TOKEN")
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "MARKER-HANDLE")
    path = fake_cli(
        tmp_path,
        "result = {'argv': sys.argv[1:], 'env': dict(os.environ)}\n"
        "print(json.dumps({'ok': True, 'result': result}))",
    )
    result = await OrcaCli(path)(["terminal", "send", "--text=a; $(id) `x`\nb"])
    assert result["argv"] == ["terminal", "send", "--text=a; $(id) `x`\nb", "--json"]
    assert "MARKER" not in json.dumps(result["env"])
    assert set(child_environment()) <= {"PATH", "LANG", "HOME", "XDG_RUNTIME_DIR"}


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('print(json.dumps({"ok": False, "error": {"code": "nope"}}))', OrcaError),
        ('print("garbage")', OrcaUnclearError),
        ('print(json.dumps({"ok": True}))', OrcaUnclearError),
        ('print(json.dumps({"ok": False, "error": {"code": 3}}))', OrcaUnclearError),
        ("print(json.dumps([1]))", OrcaUnclearError),
        ("time.sleep(5)", OrcaUnclearError),
        ('sys.stdout.write("x" * 5_000_000)', OrcaUnclearError),
    ],
)
async def test_cli_failures(tmp_path: Path, body: str, error: type[Exception]) -> None:
    with pytest.raises(error):
        await OrcaCli(fake_cli(tmp_path, body), timeout_sec=1.0)(["terminal", "list"])


async def test_cli_missing_and_version(
    site: Site, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with pytest.raises(OrcaUnavailableError):
        await OrcaCli(tmp_path / "none")(["terminal", "list"])
    for version, level in (("1.4.323", "INFO"), ("9.9.9", "WARNING")):
        path = fake_cli(tmp_path, f'print("{version}")')
        value = OrcaBackend(
            OrcaSettings(**{**site.settings().__dict__, "cli": path}), runner=site.orca
        )
        caplog.clear()
        caplog.set_level("INFO")
        await value.check_version()
        assert version in caplog.text
        assert level in caplog.text
        value.close()
    missing = site.backend()
    await missing.check_version()
    assert "確かめられません" in caplog.text
    missing.close()


# ---- 設定 ----


def orca_config(site: Site, **changes: Any) -> dict[str, Any]:
    orca = {
        "cli": "/usr/local/bin/orca",
        "claude": "/usr/local/bin/claude",
        "model": "haiku",
        "worktree": "path:/srv/worktree",
    }
    return {
        "version": 1,
        "socket": str(site.sock_dir / "b.sock"),
        "socket_gid": 1,
        "state_dir": str(site.state),
        "token_env": "T_BRIDGE",
        "workspaces": {"tsumugi": str(site.workspace)},
        "orca": {**orca, **changes},
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"permission_mode": "bypassPermissions"},
        {"extra_args": ["--dangerously-skip-permissions"]},
        {"model": "--dangerously-skip-permissions"},
        {"model": "a b"},
        {"cli": "orca"},
        {"worktree": "active"},
        {"protected_paths": ["relative"]},
    ],
)
def test_config_cannot_loosen_the_launch(site: Site, changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="orca"):
        BridgeConfig.model_validate(orca_config(site, **changes))


def test_protected_path_must_not_contain_a_workspace(site: Site) -> None:
    data = orca_config(site, protected_paths=[str(site.root)])
    with pytest.raises(ValueError, match="重ならない"):
        BridgeConfig.model_validate(data)


def test_bridge_backend_is_created_from_the_config(site: Site) -> None:
    config = BridgeConfig.model_validate(orca_config(site))
    backend = cli.create_bridge_backend(config)
    assert isinstance(backend, OrcaBackend)
    assert config.socket.parent in backend._s.protected_paths
    backend.close()


# ---- ブリッジを通した流れ ----


async def test_through_the_bridge(site: Site) -> None:
    data = orca_config(site)
    data["socket_gid"] = os.getgid()
    loaded = LoadedBridgeConfig(BridgeConfig.model_validate(data), TOKEN.encode())

    async def serve() -> tuple[BridgeServer, OrcaBackend]:
        orca = site.backend()
        server = BridgeServer(loaded, orca)
        await server.start()
        return server, orca

    server, orca = await serve()
    client = BridgeBackend(site.sock_dir / "b.sock", TOKEN)
    ref = await client.start(
        workspace_key="tsumugi", agent=None, instruction=INSTRUCTION, request_id="r1"
    )
    await server.close()
    orca.close()
    assert site.orca.only.connected is True  # ブリッジを止めても、外部の作業は止めない
    site.orca.hook(site.orca.only, "Stop", last_assistant_message="停止中の返事")

    server, orca = await serve()
    received = [e async for e in client.events(ref, after=None)]
    assert received[-1].message == "停止中の返事"
    await client.send(ref, "次の指示", request_id="s1")
    await client.stop(ref)
    assert (await client.status(ref)).state == "stopped"
    await server.close()
    orca.close()


async def test_bridge_adopts_a_session_it_did_not_record(site: Site) -> None:
    data = orca_config(site)
    data["socket_gid"] = os.getgid()
    loaded = LoadedBridgeConfig(BridgeConfig.model_validate(data), TOKEN.encode())
    orca = site.backend()
    ref = await start(orca)  # 台帳に載る前に、ブリッジが落ちた状態
    server = BridgeServer(loaded, orca)
    await server.start()
    assert server.state.session(ref.external_id) is not None
    await server.close()
    orca.close()


async def test_concurrent_sends_are_serialized(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    site.orca.hook(site.orca.only, "Stop")
    results = await asyncio.gather(
        backend.send(ref, "a", request_id="1"),
        backend.send(ref, "b", request_id="2"),
        return_exceptions=True,
    )
    assert sum(isinstance(r, BackendError) for r in results) == 1
    assert len(site.orca.only.sent) == 2


# ---- 開始の途中のセッション ----


class GatedOrca(FakeOrca):
    """指定した操作の 2 回目以降を、合図まで待たせる。"""

    def __init__(self, operation: str, *, after_effect: bool, skip: int = 0) -> None:
        super().__init__()
        self.operation = operation
        self.after_effect = after_effect  # True は、実行した後で応答だけを遅らせる
        self.skip = skip
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, args: list[str]) -> dict[str, Any]:
        gated = args[1] == self.operation and not self.entered.is_set()
        if gated and self.skip:
            self.skip -= 1
            gated = False
        if not gated:
            return await super().__call__(args)
        result = await super().__call__(args) if self.after_effect else None
        self.entered.set()
        await self.release.wait()
        return result if result is not None else await super().__call__(args)


def loaded_config(site: Site) -> LoadedBridgeConfig:
    data = orca_config(site)
    data["socket_gid"] = os.getgid()
    return LoadedBridgeConfig(BridgeConfig.model_validate(data), TOKEN.encode())


@pytest.mark.parametrize(
    ("operation", "after_effect"),
    [("create", False), ("create", True), ("send", False)],
    ids=["no_terminal_yet", "terminal_listed", "handle_but_not_instructed"],
)
async def test_overlapping_start_keeps_the_one_in_progress(
    site: Site, operation: str, after_effect: bool
) -> None:
    site.orca = GatedOrca(operation, after_effect=after_effect, skip=1)
    orca = site.backend(ready_timeout_sec=5, submit_timeout_sec=5)
    server = BridgeServer(loaded_config(site), orca)  # 同時に開けるのは 2 件
    await server.start()
    client = BridgeBackend(site.sock_dir / "b.sock", TOKEN)

    def begin(request_id: str) -> asyncio.Task[SessionRef]:
        return asyncio.create_task(
            client.start(
                workspace_key="tsumugi", agent=None, instruction="x", request_id=request_id
            )
        )

    running = await begin("r0")
    first = begin("r1")
    async with asyncio.timeout(5):
        await site.orca.entered.wait()
    with pytest.raises(BackendError, match="session_limit"):
        await begin("r2")
    # 途中のセッションは、台帳に載せず、記録と鍵とフックの設定を残す
    assert [s.external_id for s in server.state.active_sessions()] == [running.external_id]
    assert len(list((site.state / "orca" / "sessions").glob("*.key"))) == 2
    site.orca.release.set()
    ref = await first
    assert server.state.session(ref.external_id) is not None
    assert (await client.status(ref)).state == "running"
    assert sum(t.connected for t in site.orca.terminals.values()) == 2
    await server.close()
    orca.close()


@pytest.mark.parametrize("fails", [False, True], ids=["succeeds", "fails"])
async def test_operations_during_start_wait_for_it(site: Site, fails: bool) -> None:
    site.orca = GatedOrca("create", after_effect=True)
    orca = site.backend(ready_timeout_sec=5, submit_timeout_sec=5)
    task = asyncio.create_task(start(orca))
    async with asyncio.timeout(5):
        await site.orca.entered.wait()
    (external_id,) = [r[0] for r in orca._db.execute("SELECT external_id FROM sessions")]
    ref = SessionRef("orca", external_id)
    assert await orca.started_sessions() == []  # 途中のものは、対象にしない
    operations = [
        asyncio.create_task(orca.status(ref)),
        asyncio.create_task(events(orca, ref)),
        asyncio.create_task(orca.send(ref, "割り込み", request_id="s")),
        asyncio.create_task(orca.stop(ref)),
    ]
    await asyncio.sleep(0.05)
    assert not any(t.done() for t in operations)
    assert site.orca.only.sent == []
    if fails:
        site.orca.submits = False
        orca._submit_timeout = 0.05
    site.orca.release.set()
    results = await asyncio.gather(*operations, return_exceptions=True)
    if fails:
        with pytest.raises(BackendError):
            await task
        assert all(isinstance(r, UnknownSessionError) for r in results)
    else:
        await task
        status, received, sent, stopped = results
        assert getattr(status, "state", None) == "running"
        assert isinstance(received, list)
        assert isinstance(sent, BackendError)  # 実行中なので送らない
        assert stopped is None
        assert (await orca.status(ref)).state == "stopped"
    assert "割り込み" not in site.orca.only.sent
    orca.close()


async def test_unlisted_terminal_is_kept_for_a_grace_period(site: Site) -> None:
    now = [1000.0]
    orca = site.backend(clock=lambda: now[0])
    hidden: list[dict[str, Any]] = []

    async def lose(args: list[str]) -> dict[str, Any]:
        if args[1] == "create":
            hidden.append(await site.orca(args))
            raise OrcaUnclearError("timeout")
        if args[1] == "list" and now[0] < 1030:
            return {"terminals": []}  # まだ一覧に出ていない
        return await site.orca(args)

    orca._run = lose
    with pytest.raises(OutcomeUnknownError):
        await start(orca)
    (external_id,) = [r[0] for r in orca._db.execute("SELECT external_id FROM sessions")]
    ref = SessionRef("orca", external_id)
    assert await orca.started_sessions() == []
    with pytest.raises(OutcomeUnknownError):
        await orca.stop(ref)  # 見つからないうちは、停止したと言わない
    assert orca._row(external_id) is not None
    now[0] = 1030
    assert await orca.started_sessions() == [(external_id, "tsumugi")]
    orca.close()


async def test_row_without_a_terminal_is_removed_after_the_grace_period(site: Site) -> None:
    now = [1000.0]
    orca = site.backend(clock=lambda: now[0])
    orca._db.execute(
        "INSERT INTO sessions (external_id, request_id, workspace_key, claude_id, state,"
        " created_at) VALUES (?, 'r', 'tsumugi', 'c', 'starting', ?)",
        ("oc-" + "e" * 32, now[0]),
    )
    now[0] += 59
    assert await orca.started_sessions() == []
    assert orca._row("oc-" + "e" * 32) is not None
    now[0] += 2
    assert await orca.started_sessions() == []
    assert orca._row("oc-" + "e" * 32) is None
    orca.close()


# ---- 確認の拒否と画面の確認 ----


EDIT_INPUT: dict[str, Any] = {
    "file_path": "src/example.py",
    "old_string": "MARKER-OLD",
    "new_string": "MARKER-NEW",
}


def iso_utc(offset_sec: float = 0.0) -> str:
    moment = datetime.now(UTC) + timedelta(seconds=offset_sec)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def transcript_lines(
    tool_id: str = "toolu_AAA",
    name: str = "Edit",
    tool_input: dict[str, Any] | None = None,
    *,
    rejected_at: str | None = None,
    is_error: bool = True,
    denial_kind: str | None = "user-rej",
    use_result: object = "User rejected tool use",
    interrupted: bool = True,
    after_assistant: bool = False,
) -> list[str]:
    """実際の Claude Code の transcript と同じ 3 行と、間に混ざるほかの行を作る。"""
    actual_input = EDIT_INPUT if tool_input is None else tool_input
    stamp = rejected_at or iso_utc(0.5)
    result_entry: dict[str, Any] = {
        "type": "user",
        "message": {
            "content": [
                {
                    "type": "tool_result",
                    "content": (
                        "The user doesn't want to proceed with this tool use. "
                        "The tool use was rejected (MARKER-REJECTED-CONTENT)"
                    ),
                    "is_error": is_error,
                    "tool_use_id": tool_id,
                }
            ]
        },
        "timestamp": stamp,
    }
    if use_result is not None:
        result_entry["toolUseResult"] = use_result
    if denial_kind is not None:
        result_entry["toolDenialKind"] = denial_kind
    lines = [
        json.dumps({"type": "attachment", "attachment": {"kind": "note"}}),
        "{壊れた行",
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": tool_id,
                            "name": name,
                            "input": actual_input,
                        }
                    ]
                },
                "timestamp": iso_utc(0.0),
            }
        ),
        json.dumps({"type": "system", "subtype": "hook"}),
        json.dumps(result_entry),
        json.dumps({"type": "api-request", "durationMs": 12}),
    ]
    if interrupted:
        lines.append(
            json.dumps(
                {
                    "type": "user",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "[Request interrupted by user for tool use]",
                            }
                        ]
                    },
                    "timestamp": stamp,
                }
            )
        )
    if after_assistant:
        lines.append(
            json.dumps(
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "別の方法を考えます"}]},
                    "timestamp": iso_utc(1.0),
                }
            )
        )
    return lines


def test_input_digest_normalizes_empty_optional_fields() -> None:
    base = {"file_path": "src/日本語.py", "count": 0, "active": True}
    with_defaults = {
        "active": True,
        "count": 0,
        "replace_all": False,
        "empty": "",
        "missing": None,
        "file_path": "src/日本語.py",
    }
    assert orca_hook.input_digest(base) == orca_hook.input_digest(with_defaults)
    assert orca_hook.input_digest(base) != orca_hook.input_digest({**base, "count": 1})
    assert orca_hook.input_digest(base) != orca_hook.input_digest({**base, "replace_all": True})


async def test_rejection_moves_to_idle_with_note_and_allows_next_send(
    site: Site, backend: OrcaBackend, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    ref = await start(backend)
    terminal = site.orca.only
    site.orca.confirm(terminal, "Edit", EDIT_INPUT)
    waiting = (await events(backend, ref))[-1]
    assert waiting.state == "waiting_approval"
    # 確認が出ている間は、transcript に呼び出しの行がまだない
    site.orca.write_transcript(terminal, [json.dumps({"type": "attachment"})])
    assert (await backend.status(ref)).state == "waiting_approval"

    written = site.orca.write_transcript(terminal, transcript_lines())
    assert written == (
        site.fake_home_dir
        / ".claude"
        / "projects"
        / "tsumugi"
        / f"{site.orca.session_id(terminal)}.jsonl"
    )
    (rejected,) = await events(backend, ref, waiting.cursor)
    assert rejected.state == "idle"
    assert rejected.note == "rejected"
    assert (await backend.status(ref)).state == "idle"
    assert "MARKER-" not in caplog.text
    assert b"MARKER-" not in (site.state / "orca.db").read_bytes()

    await backend.send(ref, "別の方法で続けて", request_id="s1")
    assert terminal.sent[-1] == "別の方法で続けて"
    assert (await backend.status(ref)).state == "running"

    # waiting_input でも、誤差 1 秒以内・片方の拒否目印だけで idle に戻る
    question_input = {"questions": [{"question": "どれ?"}]}
    site.orca.confirm(terminal, "AskUserQuestion", question_input, "toolu_ASK")
    asked = (await events(backend, ref, rejected.cursor))[-1]
    assert asked.state == "waiting_input"
    site.orca.write_transcript(
        terminal,
        transcript_lines(
            "toolu_ASK",
            "AskUserQuestion",
            question_input,
            rejected_at=iso_utc(-0.4),
            denial_kind="user-rej-esc",
            use_result=None,
        ),
    )
    (after_question,) = await events(backend, ref, asked.cursor)
    assert (after_question.state, after_question.note) == ("idle", "rejected")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"interrupted": False},
        {"after_assistant": True},
        {"rejected_at": None, "is_error": False, "denial_kind": None, "use_result": {"ok": True}},
    ],
    ids=["no_interrupt_marker", "assistant_continues", "approved_tool_result"],
)
async def test_rejection_without_stop_condition_stays_waiting(
    site: Site, backend: OrcaBackend, kwargs: dict[str, Any]
) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    site.orca.confirm(terminal, "Edit", EDIT_INPUT)
    site.orca.write_transcript(terminal, transcript_lines(**kwargs))
    assert (await backend.status(ref)).state == "waiting_approval"
    assert all(e.note is None for e in await events(backend, ref))
    with pytest.raises(BackendError) as ei:
        await backend.send(ref, "次", request_id="s1")
    assert ei.value.reason == "not_idle"


async def test_stale_rejection_before_hook_is_ignored(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    site.orca.write_transcript(terminal, transcript_lines("toolu_OLD", rejected_at=iso_utc(-5.0)))
    site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_OLD")
    assert (await backend.status(ref)).state == "waiting_approval"


@pytest.mark.parametrize(
    "pre_tool_use",
    [
        None,
        {"tool_name": "Write", "tool_input": EDIT_INPUT},
        {"tool_name": "Edit", "tool_input": {**EDIT_INPUT, "new_string": "other"}},
    ],
    ids=["none", "other_tool", "other_input"],
)
async def test_confirmation_without_matching_pre_tool_use_stays_waiting(
    site: Site, backend: OrcaBackend, pre_tool_use: dict[str, Any] | None
) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    if pre_tool_use is not None:
        site.orca.hook(terminal, "PreToolUse", tool_use_id="toolu_AAA", **pre_tool_use)
    site.orca.hook(terminal, "PermissionRequest", tool_name="Edit", tool_input=EDIT_INPUT)
    site.orca.write_transcript(terminal, transcript_lines())
    assert (await backend.status(ref)).state == "waiting_approval"
    assert all(e.note is None for e in await events(backend, ref))


async def test_pre_tool_use_alone_changes_nothing(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    before = await events(backend, ref)
    for number in range(60):
        site.orca.hook(
            terminal,
            "PreToolUse",
            tool_name="Edit",
            tool_input=EDIT_INPUT,
            tool_use_id=f"toolu_{number}",
        )
    assert (await backend.status(ref)).state == "running"
    assert await events(backend, ref) == before
    row = backend._row(ref.external_id)
    assert row is not None
    assert [c.tool_use_id for c in row.recent_tool_uses] == [f"toolu_{n}" for n in range(10, 60)]


async def test_approved_call_without_result_stays_waiting(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    site.orca.confirm(terminal, "Edit", EDIT_INPUT)
    # 許可した直後は、呼び出しの行があっても、結果の行がまだない
    site.orca.write_transcript(terminal, transcript_lines()[:4])
    assert (await backend.status(ref)).state == "waiting_approval"


async def test_same_input_twice_matches_the_latest_call(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    site.orca.hook(
        terminal, "PreToolUse", tool_name="Edit", tool_input=EDIT_INPUT, tool_use_id="toolu_FIRST"
    )
    site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_SECOND")
    old_lines = transcript_lines("toolu_FIRST")
    site.orca.write_transcript(terminal, old_lines)
    assert (await backend.status(ref)).state == "waiting_approval"
    site.orca.write_transcript(terminal, old_lines + transcript_lines("toolu_SECOND"))
    assert (await backend.status(ref)).state == "idle"


async def test_second_confirmation_with_same_input_waits_for_new_tool_use(
    site: Site, backend: OrcaBackend
) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    first_lines = transcript_lines("toolu_FIRST", rejected_at=iso_utc(0.2))
    site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_FIRST")
    site.orca.write_transcript(terminal, first_lines)
    assert (await backend.status(ref)).state == "idle"

    await backend.send(ref, "もう一度", request_id="s1")
    # 同じ入力の 2 回目の確認だが、transcript にはまだ今の tool_use が書かれていない
    site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_SECOND")
    assert (await backend.status(ref)).state == "waiting_approval"
    with pytest.raises(BackendError) as ei:
        await backend.send(ref, "まだ待っている", request_id="s2")
    assert ei.value.reason == "not_idle"

    # 2 回目の拒否が追記されれば idle になる
    second_lines = first_lines + transcript_lines("toolu_SECOND", rejected_at=iso_utc(0.5))
    site.orca.write_transcript(terminal, second_lines)
    received = await events(backend, ref)
    assert (received[-1].state, received[-1].note) == ("idle", "rejected")


async def test_multiple_confirmations(site: Site, backend: OrcaBackend) -> None:
    ref = await start(backend)
    terminal = site.orca.only
    first_input = {"file_path": "first.py", "old_string": "a", "new_string": "b"}
    second_input = {"file_path": "second.py", "old_string": "c", "new_string": "d"}
    third_input = {"file_path": "third.py", "old_string": "e", "new_string": "f"}

    # 1 つ目は許可されて PostToolUse で進み、2 つ目で拒否される
    site.orca.confirm(terminal, "Edit", first_input, "toolu_1")
    site.orca.hook(terminal, "PostToolUse", tool_name="Edit")
    site.orca.confirm(terminal, "Edit", second_input, "toolu_2")
    approved_first = transcript_lines(
        "toolu_1",
        "Edit",
        first_input,
        is_error=False,
        denial_kind=None,
        use_result={"ok": True},
        interrupted=False,
    )
    rejected_second = transcript_lines("toolu_2", "Edit", second_input)
    site.orca.write_transcript(terminal, approved_first + rejected_second)
    assert (await backend.status(ref)).state == "idle"

    # 並行して複数の PermissionRequest があるとき、どれかが拒否されれば idle になる
    await backend.send(ref, "次へ", request_id="s1")
    site.orca.confirm(terminal, "Edit", second_input, "toolu_3")
    site.orca.confirm(terminal, "Edit", third_input, "toolu_4")
    site.orca.write_transcript(
        terminal,
        approved_first + rejected_second + transcript_lines("toolu_3", "Edit", second_input),
    )
    received = await events(backend, ref)
    assert (received[-1].state, received[-1].note) == ("idle", "rejected")


async def test_unusable_or_unsafe_transcript_stays_waiting(site: Site) -> None:
    orca = site.backend()
    ref = await start(orca)
    terminal = site.orca.only
    claude_id = site.orca.session_id(terminal)
    projects = site.fake_home_dir / ".claude" / "projects"

    # transcript_path がない、またはファイルがまだ無い
    site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_OK", transcript_path=None)
    assert (await orca.status(ref)).state == "waiting_approval"
    site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_OK")
    assert (await orca.status(ref)).state == "waiting_approval"

    # 壊れた内容・想定外の型・巨大な ID
    valid = transcript_lines("toolu_OK")
    huge_id = transcript_lines("t" * 1000)
    site.orca.write_transcript(terminal, ["not json", "[]", "123", '{"type":"user","message":1}'])
    assert (await orca.status(ref)).state == "waiting_approval"
    site.orca.write_transcript(terminal, huge_id)
    assert (await orca.status(ref)).state == "waiting_approval"

    # 大きいファイル: 拒否の後に 1 MiB を超える行が続くと末尾 1 MiB に入らず変えない
    padding = [json.dumps({"type": "system", "data": "x" * 10_000}) for _ in range(120)]
    site.orca.write_transcript(terminal, valid + padding)
    assert (await orca.status(ref)).state == "waiting_approval"

    # 別の claude_id のファイル名、置き場所の外、シンボリックリンク(ファイルと途中ディレクトリ)
    wrong_name = projects / "tsumugi" / "other-session.jsonl"
    outside = site.root / f"{claude_id}.jsonl"
    real_dir = projects / "real"
    real_file = real_dir / f"{claude_id}.jsonl"
    site.orca.write_transcript(terminal, valid, path=wrong_name)
    site.orca.write_transcript(terminal, valid, path=outside)
    site.orca.write_transcript(terminal, valid, path=real_file)
    file_link = projects / "file_link" / f"{claude_id}.jsonl"
    file_link.parent.mkdir(parents=True)
    file_link.symlink_to(real_file)
    dir_link = projects / "dir_link"
    dir_link.symlink_to(real_dir)
    traversed = f"{projects}/real/../../{claude_id}.jsonl"

    for bad_path in (wrong_name, outside, file_link, dir_link / f"{claude_id}.jsonl", traversed):
        site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_OK", transcript_path=str(bad_path))
        assert (await orca.status(ref)).state == "waiting_approval"

    # 先頭に 1 MiB 超の記録があっても、正規の場所の末尾 1 MiB に今回の拒否があれば idle になる
    normal = site.orca.write_transcript(terminal, padding + valid)
    site.orca.confirm(terminal, "Edit", EDIT_INPUT, "toolu_OK", transcript_path=str(normal))
    assert (await orca.status(ref)).state == "idle"
    orca.close()


async def test_confirmation_screen_blocks_idle_and_send(
    site: Site, backend: OrcaBackend, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("DEBUG")
    ref = await start(backend)
    terminal = site.orca.only
    site.orca.confirm(terminal, "Edit", EDIT_INPUT)
    site.orca.write_transcript(terminal, transcript_lines())

    # 画面に確認の目印がある、または読めない間は idle にしない
    site.orca.screen = ["MARKER-SCREEN", "  Enter to confirm · Esc to cancel"]
    assert (await backend.status(ref)).state == "waiting_approval"
    with pytest.raises(BackendError) as ei:
        await backend.send(ref, "送らない", request_id="s0")
    assert ei.value.reason == "not_idle"
    assert terminal.sent == [INSTRUCTION]

    site.orca.screen = []
    site.orca.fail("read", OrcaError("x"))
    assert (await backend.status(ref)).state == "waiting_approval"
    site.orca.read_result = {"terminal": {"tail": 123}}
    assert (await backend.status(ref)).state == "waiting_approval"

    # 画面が読めて確認の目印も消えれば idle になる
    site.orca.read_result = None
    assert (await backend.status(ref)).state == "idle"

    # idle でも、送信の直前に画面の末尾 15 行に esc to cancel があれば送らない
    site.orca.screen = ["line"] * 5 + ["MARKER-SCREEN esc to cancel"]
    with pytest.raises(BackendError) as ei:
        await backend.send(ref, "送らない", request_id="s1")
    assert not isinstance(ei.value, OutcomeUnknownError)
    assert ei.value.reason == "not_idle"
    assert terminal.sent == [INSTRUCTION]

    # 画面が読めなければ orca_unclear で送らない
    site.orca.screen = []
    for failure in (OrcaError("x"), OrcaUnclearError("timeout")):
        site.orca.fail("read", failure)
        with pytest.raises(BackendError) as ei:
            await backend.send(ref, "送らない", request_id="s2")
        assert not isinstance(ei.value, OutcomeUnknownError)
        assert ei.value.reason == "orca_unclear"
    site.orca.read_result = {"terminal": {}}
    with pytest.raises(BackendError) as ei:
        await backend.send(ref, "送らない", request_id="s3")
    assert not isinstance(ei.value, OutcomeUnknownError)
    assert ei.value.reason == "orca_unclear"
    assert terminal.sent == [INSTRUCTION]
    assert "MARKER-SCREEN" not in caplog.text

    # 16 行以上前の古い目印だけなら送れる
    site.orca.read_result = None
    site.orca.screen = ["esc to cancel"] + ["通常の出力"] * 15
    await backend.send(ref, "送れる指示", request_id="s4")
    assert terminal.sent[-1] == "送れる指示"


async def test_rejection_after_bridge_restart_and_legacy_db_upgrade(site: Site) -> None:
    # 旧スキーマの DB でも ALTER TABLE で列を足して開ける
    legacy_db = site.state / "orca.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE sessions (
            external_id    TEXT PRIMARY KEY,
            request_id     TEXT NOT NULL UNIQUE,
            workspace_key  TEXT NOT NULL,
            claude_id      TEXT NOT NULL,
            handle         TEXT,
            state          TEXT NOT NULL,
            stop_requested INTEGER NOT NULL DEFAULT 0,
            next_seq       INTEGER NOT NULL DEFAULT 1,
            started        INTEGER NOT NULL DEFAULT 0,
            prompt_digest  TEXT,
            submitted      TEXT,
            created_at     REAL NOT NULL
        );
        CREATE TABLE events (
            external_id TEXT NOT NULL,
            seq         INTEGER NOT NULL,
            state       TEXT NOT NULL,
            message     TEXT,
            prompt_id   TEXT,
            prompt_kind TEXT,
            prompt_text TEXT,
            PRIMARY KEY (external_id, seq)
        );
        """
    )
    conn.close()

    loaded = loaded_config(site)
    first_orca = site.backend()
    first_server = BridgeServer(loaded, first_orca)
    await first_server.start()
    client = BridgeBackend(site.sock_dir / "b.sock", TOKEN)
    ref = await client.start(
        workspace_key="tsumugi", agent=None, instruction=INSTRUCTION, request_id="r1"
    )
    terminal = site.orca.only
    site.orca.confirm(terminal, "Edit", EDIT_INPUT)
    waiting = [e async for e in client.events(ref, after=None)][-1]
    assert waiting.state == "waiting_approval"

    # スプールを取り込んだ後でブリッジを止め、停止中に端末で拒否された状態にする
    await first_server.close()
    first_orca.close()
    site.orca.write_transcript(terminal, transcript_lines())

    second_orca = site.backend()
    second_server = BridgeServer(loaded, second_orca)
    await second_server.start()
    (rejected,) = [e async for e in client.events(ref, after=waiting.cursor)]
    assert (rejected.state, rejected.note) == ("idle", "rejected")
    await client.send(ref, "再起動後の指示", request_id="s1")
    assert terminal.sent[-1] == "再起動後の指示"
    await second_server.close()
    second_orca.close()
