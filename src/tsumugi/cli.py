"""コマンドラインの入口: `tsumugi check-config|migrate|audit verify|run`。

`run` は、基盤の Adapter がまだないので、設定と policy の検証、DB の準備、期限切れの削除だけを
行って終了する(Adapter を追加したら、`create_adapters` が返すようにする)。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from tsumugi.adapters.base import Adapter
from tsumugi.app import DB_NAME, App, protect_process_memory, run_app
from tsumugi.config.loader import ConfigError, DataDirLock, LoadedConfig, load_config
from tsumugi.core.audit import AuditLog
from tsumugi.core.bodylog import BodyLog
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


async def _prepare(loaded: LoadedConfig) -> list[int]:
    """DB を用意し、期限切れの監査ログと本文ログを削除する。"""
    cfg = loaded.config
    admins = {p.id for p in cfg.auth.admins}
    async with await Store.open(cfg.instance.data_dir / DB_NAME) as store:
        audit = _audit_log(loaded, store)
        bodylog = await BodyLog.open(
            cfg.instance.data_dir,
            audit=audit,
            is_admin=admins.__contains__,
            retain_days=cfg.bodylog.retain_days,
        )
        try:
            await bodylog.purge_expired()
            await audit.purge_expired()
        finally:
            await bodylog.close()
        return store.applied_migrations


async def _audit_verify(loaded: LoadedConfig) -> int:
    cfg = loaded.config
    async with await Store.open(cfg.instance.data_dir / DB_NAME) as store:
        report = await _audit_log(loaded, store).verify_report()
    if report.ok:
        print(f"監査ログの検証: OK({report.checked} 行、先頭ハッシュ {report.head_hash})")
        return 0
    print(f"監査ログの検証: 失敗 {report.error}", file=sys.stderr)
    return 1


def create_adapters(loaded: LoadedConfig) -> list[Adapter]:
    """設定の adapters の実装を作る。Discord の実装は、次の段階で追加する。"""
    return []


async def _serve(loaded: LoadedConfig, adapters: list[Adapter]) -> int:
    return await run_app(await App.build(loaded, adapters))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tsumugi")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (
        ("run", "インスタンスを起動する(Adapter は未実装)"),
        ("check-config", "設定を検証する"),
        ("migrate", "DB のマイグレーションを適用する"),
    ):
        p = sub.add_parser(name, help=help_)
        p.add_argument("--config", required=True, type=Path, help="設定ファイルのパス")
    audit = sub.add_parser("audit", help="監査ログの操作")
    audit_sub = audit.add_subparsers(dest="audit_command", required=True)
    verify = audit_sub.add_parser("verify", help="ハッシュチェーンを検証する")
    verify.add_argument("--config", required=True, type=Path, help="設定ファイルのパス")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        loaded = _load(args)
        if args.command == "check-config":
            print("設定は有効です")
            return 0
        with DataDirLock(loaded.config.instance.data_dir):
            if args.command == "migrate":
                applied = asyncio.run(_migrate(loaded))
                print(f"適用したマイグレーション: {applied or 'なし'}")
                return 0
            if args.command == "audit":
                return asyncio.run(_audit_verify(loaded))
            # run
            if adapters := create_adapters(loaded):
                protect_process_memory()
                return asyncio.run(_serve(loaded, adapters))
            applied = asyncio.run(_prepare(loaded))
            print(f"適用したマイグレーション: {applied or 'なし'}")
            print("tsumugi run は未実装です(Discord の Adapter がありません)", file=sys.stderr)
            return 2
    except ConfigError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
