"""hub-bridge: ホストで動き、`AgentBackend` の操作だけを Unix ソケットで公開する(5.3 節の C)。

コマンド、パス、実行ファイル、フックの定義は、呼び出し側から受け取らない。ブリッジが止まっても、
外部の作業は止めない。ログに、本文とトークンを残さない。
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hmac
import logging
import os
import signal
import socket
import stat
import time
from collections import deque
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import asdict
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO, Any

from pydantic import BaseModel, ValidationError

from tsumugi.backends import wire
from tsumugi.backends.bridge_config import BridgeConfig, LoadedBridgeConfig
from tsumugi.backends.bridge_state import BridgeState, digest
from tsumugi.backends.scrub import Scrubber
from tsumugi.config.loader import ConfigError
from tsumugi.core.hub.backend import (
    AgentBackend,
    BackendError,
    BackendEvent,
    BackendOfflineError,
    Capabilities,
    ErrorReason,
    OutcomeUnknownError,
    PromptNotOpenError,
    SessionRef,
    UnknownSessionError,
    UnsupportedOperationError,
)
from tsumugi.core.hub.input_check import unsafe_input_reason

logger = logging.getLogger("tsumugi.hub_bridge")

MAX_CONNECTIONS = 8
_READ_TIMEOUT_SEC = 10.0
_BUSY_TIMEOUT_SEC = 2.0
_WRITE_TIMEOUT_SEC = 10.0
_BACKEND_TIMEOUT_SEC = 25.0
_SHUTDOWN_TIMEOUT_SEC = 5.0
_EVENTS_BUDGET_BYTES = 1_500_000
_SOCKET_PATH_MAX = 100
# 1 分あたりの上限。停止(止める側の操作)は、制限しない
_RATE_LIMITS = {"all": 1200, "change": 30, "start": 6, "unauthorized": 30}
_CHANGE_OPS = frozenset({"start", "send", "resume", "answer", "decide", "interrupt"})
# ブリッジだけで理由が分かるコード。理由コードも同じ名前
_OWN_REASONS: dict[wire.ErrorCode, ErrorReason] = {
    "session_limit": "session_limit",
    "unknown_workspace": "unknown_workspace",
    "rate_limited": "rate_limited",
    "unauthorized": "unauthorized",
    "busy": "busy",
}


class BridgeError(Exception):
    def __init__(self, code: wire.ErrorCode) -> None:
        self.code: wire.ErrorCode = code
        super().__init__(code)


class RateLimiter:
    def __init__(self, limits: Mapping[str, int], clock: Callable[[], float]) -> None:
        self._limits = limits
        self._clock = clock
        self._hits: dict[str, deque[float]] = {k: deque() for k in limits}

    def allow(self, kind: str) -> bool:
        hits = self._hits[kind]
        now = self._clock()
        while hits and now - hits[0] >= 60:
            hits.popleft()
        if len(hits) >= self._limits[kind]:
            return False
        hits.append(now)
        return True


# ---- 起動時の権限の確認 ----


def check_directory(path: Path, *, gid: int | None) -> None:
    """ディレクトリが、自分のもので、ほかの利用者に開いていないことを確かめる。

    `gid` を指定すると、そのグループだけに読み取りと通過を許す(書き込みは不可)。
    指定しなければ、自分だけ。上の階層は、ほかの利用者が差し替えられないことを確かめる。
    """
    try:
        info = path.lstat()
    except OSError as e:
        raise ConfigError([f"ディレクトリがありません: {path.name}"]) from e
    if not stat.S_ISDIR(info.st_mode):
        raise ConfigError([f"ディレクトリではありません(リンクは不可): {path.name}"])
    if info.st_uid != os.geteuid():
        raise ConfigError([f"ディレクトリの所有者が違います: {path.name}"])
    mode = stat.S_IMODE(info.st_mode)
    forbidden = 0o077 if gid is None else 0o027
    if mode & forbidden:
        wanted = "0700" if gid is None else "0750(または 2750)"
        raise ConfigError(
            [f"ディレクトリの権限が緩すぎます: {path.name} は {mode:04o}({wanted} にしてください)"]
        )
    if gid is not None and info.st_gid != gid:
        raise ConfigError([f"ディレクトリの所有グループを {gid} にしてください: {path.name}"])
    for parent in path.parents:
        above = parent.stat()
        if above.st_uid not in (0, os.geteuid()) or (
            above.st_mode & stat.S_IWOTH and not above.st_mode & stat.S_ISVTX
        ):
            raise ConfigError([f"上の階層を、ほかの利用者が変えられます: {path.name}"])


def _is_executable_file(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def check_bridge_paths(config: BridgeConfig) -> None:
    """ソケットのパスの長さと、ソケット・状態のディレクトリの権限を確かめる。"""
    if len(os.fsencode(config.socket)) > _SOCKET_PATH_MAX:
        raise ConfigError(["ソケットのパスが長すぎます"])
    check_directory(config.socket.parent, gid=config.socket_gid)
    check_directory(config.state_dir, gid=None)


def check_bridge_preflight(config: BridgeConfig) -> None:
    """`hub-bridge --check` の検査。ファイルやソケットは作らない。"""
    orca = config.orca
    if orca is None:
        raise ConfigError(["orca の設定がありません"])
    check_bridge_paths(config)
    if config.socket_gid != os.getegid() and config.socket_gid not in os.getgroups():
        raise ConfigError(["実行する利用者が socket_gid のグループに属していません"])
    problems = [
        f"{label} は実行できるファイルではありません"
        for label, binary in (("orca.cli", orca.cli), ("orca.claude", orca.claude))
        if not _is_executable_file(binary)
    ]
    if problems:
        raise ConfigError(problems)


def _remove_stale_socket(path: Path) -> None:
    """残っている古いソケットだけを消す。動いている相手がいれば、消さずに断る。"""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode):
        raise ConfigError(["ソケットの場所に、ソケットでないものがあります"])
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(2)
    try:
        probe.connect(os.fspath(path))
    except ConnectionRefusedError:
        path.unlink()
        return
    except OSError as e:
        raise ConfigError([f"古いソケットを確かめられません({type(e).__name__})"]) from e
    finally:
        probe.close()
    raise ConfigError(["別の hub-bridge が、このソケットで動いています"])


def _lock(path: Path) -> IO[str]:
    handle = path.open("a", encoding="utf-8")
    try:
        path.chmod(0o600)
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        handle.close()
        raise ConfigError(["hub-bridge はすでに動いています"]) from e
    return handle


class BridgeServer:
    def __init__(
        self,
        loaded: LoadedBridgeConfig,
        backend: AgentBackend,
        *,
        clock: Callable[[], float] = time.monotonic,
        read_timeout_sec: float = _READ_TIMEOUT_SEC,
        backend_timeout_sec: float = _BACKEND_TIMEOUT_SEC,
        home: Path | None = None,
    ) -> None:
        self._config: BridgeConfig = loaded.config
        self._scrub = Scrubber(loaded.config.workspaces, home or Path.home())
        self._token = loaded.token
        self._backend = backend
        self._rate = RateLimiter(_RATE_LIMITS, clock)
        self._read_timeout = read_timeout_sec
        self._backend_timeout = backend_timeout_sec
        self._server: asyncio.Server | None = None
        self._state: BridgeState | None = None
        self._locks: list[IO[str]] = []
        self._inode: int | None = None
        self._connections: set[asyncio.Task[Any]] = set()
        self._running: set[asyncio.Task[Any]] = set()
        self._starting = 0  # 開始と再開の実行中の数(同時セッションの上限に数える)
        self._log_handler: logging.Handler | None = None

    # ---- 起動と終了 ----

    async def start(self) -> None:
        cfg = self._config
        path = cfg.socket
        check_bridge_paths(cfg)
        try:
            self._locks.append(_lock(cfg.state_dir / "bridge.lock"))
            self._locks.append(_lock(path.parent / ".bridge.lock"))
            _remove_stale_socket(path)
            self._open_log()
            self._state = BridgeState(cfg.state_dir / "bridge.db")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            previous = os.umask(0o177)
            try:
                sock.bind(os.fspath(path))
            finally:
                os.umask(previous)
            self._inode = path.lstat().st_ino
            try:
                os.chown(path, -1, cfg.socket_gid)
            except OSError as e:
                sock.close()
                raise ConfigError(["ソケットの所有グループを設定できません"]) from e
            path.chmod(0o660)
            self._server = await asyncio.start_unix_server(
                self._accept, sock=sock, limit=wire.MAX_REQUEST_BYTES
            )
        except BaseException:
            await self.close()
            raise
        # 接続先が起動の準備(版の確認など)を持っていれば行う
        check = getattr(self._backend, "check_version", None)
        if check is not None:
            await check()
        await self._adopt()
        logger.info("hub-bridge を開始しました(作業場所 %d 件)", len(cfg.workspaces))

    async def close(self) -> None:
        """受け付けを止めて片付ける。外部の作業は止めない。"""
        if self._server is not None:
            self._server.close()
        for task in list(self._connections):
            task.cancel()
        if self._running:
            # 実行中の操作は、少し待つ。終わらなければ pending のまま残る(再送は実行しない)
            _, pending = await asyncio.wait(self._running, timeout=_SHUTDOWN_TIMEOUT_SEC)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        await asyncio.gather(*self._connections, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None
        if self._inode is not None:
            # 自分が作ったソケットだけを消す
            with contextlib.suppress(FileNotFoundError):
                if self._config.socket.lstat().st_ino == self._inode:
                    self._config.socket.unlink()
            self._inode = None
        if self._state is not None:
            self._state.close()
            self._state = None
        for handle in self._locks:
            handle.close()
        self._locks.clear()
        if self._log_handler is not None:
            logger.removeHandler(self._log_handler)
            self._log_handler.close()
            self._log_handler = None

    def _open_log(self) -> None:
        path = self._config.state_dir / "bridge.log"
        handler = RotatingFileHandler(path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        path.chmod(0o600)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        self._log_handler = handler

    async def serve_until(self, stopping: asyncio.Event) -> None:
        await self.start()
        try:
            await stopping.wait()
        finally:
            await self.close()

    # ---- 接続 ----

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        try:
            if len(self._connections) >= MAX_CONNECTIONS * 4:
                return
            busy = len(self._connections) >= MAX_CONNECTIONS
            self._connections.add(task)
            if busy:
                # 要求は読み捨てて、実行していないと答える(読まずに閉じると、相手には分からない)
                async with asyncio.timeout(_BUSY_TIMEOUT_SEC):
                    await reader.readline()
                logger.warning("-: busy reason=busy")
                await self._respond(writer, _error("busy"))
                return
            await self._serve_one(reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("接続の処理に失敗しました(%s)", type(e).__name__)
        finally:
            self._connections.discard(task)
            writer.close()

    async def _respond(self, writer: asyncio.StreamWriter, response: dict[str, Any]) -> None:
        with contextlib.suppress(OSError, TimeoutError):
            async with asyncio.timeout(_WRITE_TIMEOUT_SEC):
                writer.write(wire.encode(response))
                await writer.drain()

    async def _serve_one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            async with asyncio.timeout(self._read_timeout):
                line = await reader.readline()
        except TimeoutError, OSError:
            return
        except ValueError:  # 上限より長い行
            logger.warning("大きすぎる要求を断りました")
            await self._respond(writer, _error("bad_request"))
            return
        if not line.endswith(b"\n"):
            return  # 途中で切れた要求は、実行しない
        await self._respond(writer, await self.handle(line))

    async def handle(self, line: bytes) -> dict[str, Any]:
        """1 件の要求を処理して、応答を返す。"""
        try:
            request = wire.Request.model_validate(wire.decode(line))
        except ValueError, ValidationError:
            logger.warning("形式の違う要求を断りました")
            return _error("bad_request")
        # 中身を見る前に認証する。比較は定数時間
        if not hmac.compare_digest(request.token.encode("utf-8", "surrogatepass"), self._token):
            if not self._rate.allow("unauthorized"):
                return _error("rate_limited")
            # 認証していない相手の文字列は、ログに出さない
            op = request.op if request.op in wire.PARAMS else "-"
            logger.warning("%s: unauthorized reason=unauthorized", op)
            return _error("unauthorized")
        model = wire.PARAMS.get(request.op)
        if model is None:
            logger.warning("知らない操作を断りました")
            return _error("bad_request")
        try:
            params = model.model_validate(request.params)
        except ValidationError:
            logger.warning("%s: 形式の違う項目を断りました", request.op)
            return _error("bad_request")
        text = getattr(params, "instruction", None) or getattr(params, "text", None)
        if text is not None and unsafe_input_reason(text) is not None:
            logger.warning("%s: 送れない形の文字列を断りました", request.op)
            return _error("bad_request")
        if request.op != "stop" and not self._allowed_rate(request.op):
            logger.warning("%s: rate_limited reason=rate_limited", request.op)
            return _error("rate_limited")
        try:
            result = await self._dispatch(request.op, params)
        except BridgeError as e:
            logger.info("%s: %s reason=%s", request.op, e.code, _OWN_REASONS.get(e.code, "-"))
            return _error(e.code)
        except Exception as e:
            code = _code_of(e, changes=request.op in _CHANGE_OPS or request.op == "stop")
            reason = e.reason if isinstance(e, BackendError) else None
            logger.info("%s: %s reason=%s(%s)", request.op, code, reason or "-", type(e).__name__)
            return _error(code, reason)
        if request.op in _CHANGE_OPS or request.op == "stop":
            logger.info("%s: ok", request.op)
        return {"ok": True, "result": result}

    def _allowed_rate(self, op: str) -> bool:
        if not self._rate.allow("all"):
            return False
        if op in _CHANGE_OPS and not self._rate.allow("change"):
            return False
        return not (op in ("start", "resume") and not self._rate.allow("start"))

    # ---- 操作 ----

    async def _bounded[T](self, operation: Coroutine[Any, Any, T]) -> T:
        async with asyncio.timeout(self._backend_timeout):
            return await operation

    async def _shielded[T](self, operation: Coroutine[Any, Any, T], *, changed: bool) -> T:
        """変更の操作は、待つのをやめても取り消さない(結果を記録できるようにする)。"""
        task = asyncio.create_task(operation)
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        try:
            async with asyncio.timeout(self._backend_timeout):
                return await asyncio.shield(task)
        except TimeoutError:
            if changed:
                raise BridgeError("outcome_unknown") from None
            raise

    @property
    def state(self) -> BridgeState:
        assert self._state is not None
        return self._state

    async def _capabilities(self) -> Capabilities:
        try:
            return await self._bounded(self._backend.capabilities())
        except Exception as e:
            # まだ何も変えていないので、届いていない失敗にする
            raise BridgeError("offline") from e

    def _entry(self, external_id: str) -> tuple[SessionRef, str]:
        entry = self.state.session(external_id)
        if entry is None:
            raise BridgeError("unknown_session")
        return SessionRef(self._backend.name, entry.external_id), entry.workspace_key

    def _configured(self, workspace_key: str) -> None:
        if workspace_key not in self._config.workspaces:
            raise BridgeError("unknown_workspace")

    def _release_if_ended(self, external_id: str, event: BackendEvent) -> None:
        if event.state in ("stopped", "failed"):
            self.state.set_active(external_id, False)

    async def _adopt(self) -> None:
        """接続先が覚えていて台帳にないセッションを載せる(開始の途中で落ちた場合など)。"""
        started = getattr(self._backend, "started_sessions", None)
        if started is None:
            return
        try:
            for external_id, workspace_key in await self._bounded(started()):
                if self.state.session(external_id) is None:
                    self.state.add_session(external_id, workspace_key)
                    logger.info("台帳にないセッションを載せました")
        except Exception as e:
            logger.warning("接続先のセッションを読めません(%s)", type(e).__name__)

    async def _reserve_slot(self) -> None:
        # 台帳にないセッション(開始の途中で落ちたものなど)も、上限に数える
        await self._adopt()
        limit = self._config.max_sessions
        if len(self.state.active_sessions()) + self._starting < limit:
            self._starting += 1
            return
        # 上限なら、終わったものがないかを確かめる(bot が閉じたセッションは、ここで空く)
        for entry in self.state.active_sessions():
            ref = SessionRef(self._backend.name, entry.external_id)
            try:
                self._release_if_ended(
                    entry.external_id, await self._bounded(self._backend.status(ref))
                )
            except UnknownSessionError:
                self.state.set_active(entry.external_id, False)
            except Exception as e:
                logger.info("セッションの状態を確かめられません(%s)", type(e).__name__)
        if len(self.state.active_sessions()) + self._starting >= limit:
            raise BridgeError("session_limit")
        self._starting += 1

    async def _once(
        self,
        op: str,
        request_id: str,
        params: BaseModel,
        run: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
    ) -> dict[str, Any]:
        """同じ `request_id` の要求を、二重に実行しない。"""
        value = digest(params.model_dump())
        # 確認と記録の間に await を挟まないので、同時の再送でも実行は 1 回になる
        known = self.state.request(op, request_id)
        if known is not None:
            if known.digest != value:
                raise BridgeError("bad_request")
            if known.status == "done" and known.result is not None:
                return known.result
            raise BridgeError("outcome_unknown")
        self.state.begin(op, request_id, value)

        async def execute() -> dict[str, Any]:
            try:
                result = await run()
            except BackendOfflineError, BridgeError:
                self.state.forget(op, request_id)
                raise
            except OutcomeUnknownError:
                self.state.mark_unknown(op, request_id)
                raise
            except BackendError:
                self.state.forget(op, request_id)
                raise
            except Exception:
                self.state.mark_unknown(op, request_id)
                raise
            self.state.finish(op, request_id, result)
            return result

        return await self._shielded(execute(), changed=True)

    async def _dispatch(self, op: str, params: BaseModel) -> dict[str, Any]:
        match params:
            case wire.NoParams():
                return asdict(await self._capabilities())
            case wire.StartParams():
                return await self._once(op, params.request_id, params, lambda: self._start(params))
            case wire.SendParams():
                return await self._once(op, params.request_id, params, lambda: self._send(params))
            case wire.ResumeParams():
                return await self._once(op, params.request_id, params, lambda: self._resume(params))
            case wire.RefParams() if op == "stop":
                return await self._stop(params.external_id)
            case wire.RefParams() if op == "interrupt":
                ref, _ = self._entry(params.external_id)
                await self._require(lambda c: c.interrupt)
                await self._shielded(self._backend.interrupt(ref), changed=True)
                return {}
            case wire.RefParams():
                return await self._status(params.external_id)
            case wire.AnswerParams():
                ref, key = self._entry(params.external_id)
                self._configured(key)
                await self._require(lambda c: c.question)
                await self._shielded(
                    self._backend.answer(ref, params.prompt_id, params.text), changed=True
                )
                return {}
            case wire.DecideParams():
                ref, key = self._entry(params.external_id)
                self._configured(key)
                # 許可は、中継できる接続先だけ。bot の言い分に頼らず、ここで拒否する
                allow = params.allow
                await self._require(
                    lambda c: c.approval == "relay" or (c.approval == "deny_only" and not allow)
                )
                await self._shielded(
                    self._backend.decide(ref, params.prompt_id, allow=params.allow), changed=True
                )
                return {}
            case wire.EventsParams():
                return await self._events(params)
            case wire.LogParams():
                ref, _ = self._entry(params.external_id)
                await self._require(lambda c: c.log)
                # パスを置き換える前に切らないように、多めに受け取ってから切る
                text = self._scrub(
                    await self._bounded(self._backend.read_log(ref, limit=wire.MAX_LOG_CHARS))
                )
                return {"text": text[-params.limit :] if params.limit else ""}
        raise BridgeError("bad_request")

    async def _require(self, check: Callable[[Capabilities], bool]) -> None:
        if not check(await self._capabilities()):
            raise BridgeError("unsupported_operation")

    async def _start(self, params: wire.StartParams) -> dict[str, Any]:
        self._configured(params.workspace_key)
        await self._reserve_slot()
        try:
            ref = await self._backend.start(
                workspace_key=params.workspace_key,
                agent=None,
                instruction=params.instruction,
                request_id=params.request_id,
            )
            self.state.add_session(ref.external_id, params.workspace_key)
            logger.info("start: 作業場所 %s でセッションを開始しました", params.workspace_key)
        finally:
            self._starting -= 1
        return {"external_id": ref.external_id}

    async def _send(self, params: wire.SendParams) -> dict[str, Any]:
        ref, key = self._entry(params.external_id)
        self._configured(key)
        entry = self.state.session(params.external_id)
        assert entry is not None
        # 停止や終了で空いた枠のセッションを動かし直すなら、上限を確かめる
        reserved = not entry.active
        if reserved:
            await self._reserve_slot()
        try:
            await self._backend.send(ref, params.text, request_id=params.request_id)
            self.state.set_active(params.external_id, True)
        finally:
            if reserved:
                self._starting -= 1
        return {}

    async def _resume(self, params: wire.ResumeParams) -> dict[str, Any]:
        ref, key = self._entry(params.external_id)
        self._configured(key)
        await self._require(lambda c: c.resume)
        await self._reserve_slot()
        try:
            new = await self._backend.resume(ref, request_id=params.request_id)
            if new.external_id != ref.external_id:
                self.state.set_active(ref.external_id, False)
            self.state.add_session(new.external_id, key)
        finally:
            self._starting -= 1
        return {"external_id": new.external_id}

    async def _stop(self, external_id: str) -> dict[str, Any]:
        ref, _ = self._entry(external_id)
        await self._require(lambda c: c.stop)
        try:
            await self._shielded(self._backend.stop(ref), changed=True)
        except UnknownSessionError:
            self.state.set_active(external_id, False)
            raise
        self.state.set_active(external_id, False)
        return {}

    async def _status(self, external_id: str) -> dict[str, Any]:
        ref, _ = self._entry(external_id)
        try:
            event = await self._bounded(self._backend.status(ref))
        except UnknownSessionError:
            self.state.set_active(external_id, False)
            raise
        self._release_if_ended(external_id, event)
        return _event(event, self._scrub)

    async def _events(self, params: wire.EventsParams) -> dict[str, Any]:
        ref, _ = self._entry(params.external_id)
        await self._require(lambda c: c.event_stream)

        async def read() -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            size = 0
            async for event in self._backend.events(ref, after=params.after):
                item = _event(event, self._scrub)
                size += len(wire.encode(item))
                # 応答に収まる分だけ返す。続きは、次の呼び出しで cursor の後から読む
                if found and size > _EVENTS_BUDGET_BYTES:
                    break
                found.append(item)
            return found

        return {"events": await self._bounded(read())}


def _event(event: BackendEvent, scrub: Callable[[str], str]) -> dict[str, Any]:
    """外部の出力は、手元のパスを置き換え、長さを切ってから渡す。"""
    prompt = event.prompt
    body: dict[str, Any] | None = None
    if prompt is not None:
        text = scrub(prompt.text)
        choices = prompt.choices[: wire.MAX_CHOICES]
        body = {
            "prompt_id": prompt.prompt_id,
            "kind": prompt.kind,
            "text": text[: wire.MAX_PROMPT_CHARS],
            "choices": [scrub(c)[: wire.MAX_CHOICE_CHARS] for c in choices],
            # 切った場合は、全体ではない
            "complete": prompt.complete and len(text) <= wire.MAX_PROMPT_CHARS,
        }
    message = event.message
    result: dict[str, Any] = {
        "cursor": event.cursor,
        "state": event.state,
        "message": None if message is None else scrub(message)[: wire.MAX_MESSAGE_CHARS],
        "prompt": body,
    }
    if event.note is not None:
        result["note"] = event.note
    return result


def _error(code: wire.ErrorCode, reason: ErrorReason | None = None) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "reason": reason or _OWN_REASONS.get(code)}}


def _code_of(error: Exception, *, changes: bool) -> wire.ErrorCode:
    if isinstance(error, UnknownSessionError):
        return "unknown_session"
    if isinstance(error, UnsupportedOperationError):
        return "unsupported_operation"
    if isinstance(error, PromptNotOpenError):
        return "prompt_not_open"
    if isinstance(error, BackendOfflineError):
        return "offline"
    if isinstance(error, OutcomeUnknownError):
        return "outcome_unknown"
    if isinstance(error, BackendError):
        return "backend_error"
    # 想定外の失敗。変更の操作は、実行されたか分からない
    return "outcome_unknown" if changes else "backend_error"


async def run_bridge(loaded: LoadedBridgeConfig, backend: AgentBackend) -> int:
    """SIGINT か SIGTERM まで動かす。"""
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    signals = (signal.SIGINT, signal.SIGTERM)
    for sig in signals:
        loop.add_signal_handler(sig, stopping.set)
    try:
        await BridgeServer(loaded, backend).serve_until(stopping)
    finally:
        for sig in signals:
            loop.remove_signal_handler(sig)
    return 0
