"""コマンドラインの入口: `tsumugi check-config|migrate|audit verify|run`。"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from tsumugi.adapters.base import Adapter, AdapterStartError
from tsumugi.app import DB_NAME, App, protect_process_memory, run_app
from tsumugi.backends.bridge_client import BridgeBackend
from tsumugi.backends.bridge_config import BridgeConfig, load_bridge_config
from tsumugi.backends.bridge_server import check_bridge_preflight, run_bridge
from tsumugi.backends.orca_backend import OrcaBackend, OrcaSettings
from tsumugi.backends.wire import BACKEND_NAME
from tsumugi.config.loader import ConfigError, DataDirLock, LoadedConfig, load_config
from tsumugi.core.audit import AuditLog
from tsumugi.core.hub import AgentBackend, BackendError
from tsumugi.core.policy import check_mcp_config, load_tool_levels
from tsumugi.core.store.db import Store


def _load(args: argparse.Namespace) -> LoadedConfig:
    loaded = load_config(args.config)
    check_mcp_config(loaded.config, load_tool_levels())
    for w in loaded.warnings:
        print(f"警告: {w}", file=sys.stderr)
    return loaded


async def _migrate(loaded: LoadedConfig) -> list[int]:
    async with await Store.open(loaded.config.instance.data_dir / DB_NAME) as store:
        return store.applied_migrations


def _audit_log(loaded: LoadedConfig, store: Store) -> AuditLog:
    cfg = loaded.config
    return AuditLog(
        store,
        instance=cfg.instance.name,
        hmac_key=loaded.env[cfg.audit.hmac_key_env].encode("utf-8"),
        retain_days=cfg.audit.retain_days,
    )


async def _audit_verify(loaded: LoadedConfig) -> int:
    # 読み取り専用で開くので、data_dir のロックを取らず、bot の動作中でも検査できる
    path = loaded.config.instance.data_dir / DB_NAME
    if not path.is_file():
        print(f"監査ログの検証: 失敗 DB がありません: {path}", file=sys.stderr)
        return 1
    try:
        async with await Store.open_readonly(path) as store:
            report = await _audit_log(loaded, store).verify_report()
    except sqlite3.Error as e:
        print(f"監査ログの検証: 失敗 DB を読み取れません: {e}", file=sys.stderr)
        return 1
    if report.ok:
        print(f"監査ログの検証: OK({report.checked} 行、先頭ハッシュ {report.head_hash})")
        return 0
    print(f"監査ログの検証: 失敗 {report.error}", file=sys.stderr)
    return 1


def create_adapters(loaded: LoadedConfig) -> list[Adapter]:
    """設定の adapters の実装を作る。"""
    from tsumugi.adapters.discord.adapter import DiscordAdapter

    adapters: list[Adapter] = []
    for config in loaded.config.adapters:
        adapters.append(
            DiscordAdapter(
                config, loaded.env[config.token_env], loaded.config.instance.command_name
            )
        )
    return adapters


def create_hub_backends(loaded: LoadedConfig) -> dict[str, AgentBackend] | None:
    """`hub` が有効なら、ホストのブリッジにつなぐ接続先を作る。ここでは接続しない。"""
    hub = loaded.config.hub
    if hub is None or not hub.enabled or hub.bridge is None:
        return None
    token = loaded.env[hub.bridge.token_env]
    return {BACKEND_NAME: BridgeBackend(hub.bridge.socket, token)}


def create_bridge_backend(config: BridgeConfig) -> AgentBackend | None:
    """ブリッジが外部を動かす接続先。設定に `orca` がなければ、接続先はない。"""
    orca = config.orca
    if orca is None:
        return None
    return OrcaBackend(
        OrcaSettings(
            cli=orca.cli,
            claude=orca.claude,
            model=orca.model,
            worktree=orca.worktree,
            workspaces=dict(config.workspaces),
            state_dir=config.state_dir,
            protected_paths=(*orca.protected_paths, config.socket.parent),
            allow_shell=orca.allow_shell,
        )
    )


async def _hub_check(loaded: LoadedConfig) -> int:
    backends = create_hub_backends(loaded)
    if backends is None:
        print("ブリッジへの接続: 失敗 hub が有効ではありません", file=sys.stderr)
        return 1
    try:
        for backend in backends.values():
            await backend.capabilities()
    except BackendError as e:
        print(f"ブリッジへの接続: 失敗 {e}", file=sys.stderr)
        return 1
    print("ブリッジへの接続: OK")
    return 0


def _hub_bridge(path: Path, *, check: bool = False) -> int:
    protect_process_memory()
    loaded = load_bridge_config(path, os.environ)
    if check:
        check_bridge_preflight(loaded.config)
        print("ブリッジの設定と権限: OK")
        return 0
    # 設定ファイル自体も、エージェントに読み書きさせない
    config = loaded.config
    if config.orca is not None:
        orca = config.orca.model_copy(
            update={"protected_paths": [*config.orca.protected_paths, path.resolve()]}
        )
        loaded = replace(loaded, config=config.model_copy(update={"orca": orca}))
    backend = create_bridge_backend(loaded.config)
    if backend is None:
        print("エラー: 設定に orca の節がないため、hub-bridge は起動できません", file=sys.stderr)
        return 1
    return asyncio.run(run_bridge(loaded, backend))


async def _serve(loaded: LoadedConfig, adapters: list[Adapter]) -> int:
    app = await App.build(loaded, adapters, hub_backends=create_hub_backends(loaded))
    for adapter in adapters:
        adapter.on_fatal = app.request_restart
    return await run_app(app)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tsumugi")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (
        ("run", "インスタンスを起動する"),
        ("check-config", "設定を検証する"),
        ("migrate", "DB のマイグレーションを適用する"),
        ("hub-bridge", "ホストで Agent Hub の橋渡しを動かす(bot とは別の設定)"),
        ("hub-check", "ホストの hub-bridge への接続を検証する"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--config", required=True, type=Path, help="設定ファイルのパス")
        if name == "hub-bridge":
            p.add_argument("--check", action="store_true", help="起動せず設定と権限を検証する")
    audit = sub.add_parser("audit", help="監査ログの操作")
    audit_sub = audit.add_subparsers(dest="audit_command", required=True)
    verify = audit_sub.add_parser("verify", help="ハッシュチェーンを検証する")
    verify.add_argument("--config", required=True, type=Path, help="設定ファイルのパス")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "run" or (args.command == "hub-bridge" and not args.check):
        handler = logging.StreamHandler(sys.stderr)
        handler.addFilter(
            lambda record: (
                record.levelno >= logging.WARNING
                or (
                    record.levelno >= logging.INFO
                    and (record.name == "tsumugi" or record.name.startswith("tsumugi."))
                )
            )
        )
        logging.basicConfig(
            level=logging.WARNING,
            format="%(asctime)s %(levelname)s %(name)s %(message)s",
            handlers=[handler],
            force=True,
        )
        logging.getLogger("tsumugi").setLevel(logging.INFO)
    try:
        # ブリッジは bot の設定を読まない
        if args.command == "hub-bridge":
            return _hub_bridge(args.config, check=bool(args.check))
        loaded = _load(args)
        if args.command == "check-config":
            print("設定は有効です")
            return 0
        if args.command == "audit":
            return asyncio.run(_audit_verify(loaded))
        if args.command == "hub-check":
            return asyncio.run(_hub_check(loaded))
        with DataDirLock(loaded.config.instance.data_dir):
            if args.command == "migrate":
                applied = asyncio.run(_migrate(loaded))
                print(f"適用したマイグレーション: {applied or 'なし'}")
                return 0
            # run
            adapters = create_adapters(loaded)
            protect_process_memory()
            return asyncio.run(_serve(loaded, adapters))
    except (ConfigError, AdapterStartError) as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
