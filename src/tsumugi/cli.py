"""コマンドラインの入口: `tsumugi check-config|migrate|audit verify|run`。

M0 では `run` は未実装(設定の検証と DB の準備だけ行って終了する)。M1 で core を組み立てる。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from pathlib import Path

from tsumugi.config.loader import ConfigError, DataDirLock, LoadedConfig, load_config
from tsumugi.core.audit import AuditLog
from tsumugi.core.store.db import Store

DB_NAME = "tsumugi.db"


def _load(args: argparse.Namespace) -> LoadedConfig:
    loaded = load_config(args.config)
    for w in loaded.warnings:
        print(f"警告: {w}", file=sys.stderr)
    return loaded


async def _migrate(loaded: LoadedConfig) -> list[int]:
    async with await Store.open(loaded.config.instance.data_dir / DB_NAME) as store:
        return store.applied_migrations


async def _audit_verify(loaded: LoadedConfig) -> int:
    cfg = loaded.config
    async with await Store.open(cfg.instance.data_dir / DB_NAME) as store:
        audit = AuditLog(
            store,
            instance=cfg.instance.name,
            hmac_key=loaded.env[cfg.audit.hmac_key_env].encode("utf-8"),
            retain_days=cfg.audit.retain_days,
        )
        report = await audit.verify_report()
    if report.ok:
        print(f"監査ログの検証: OK({report.checked} 行、先頭ハッシュ {report.head_hash})")
        return 0
    print(f"監査ログの検証: 失敗 {report.error}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tsumugi")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_ in (
        ("run", "インスタンスを起動する(M0 では未実装)"),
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
            applied = asyncio.run(_migrate(loaded))
            print(f"適用したマイグレーション: {applied or 'なし'}")
            print("tsumugi run は M0 では未実装です(M1 で実装します)", file=sys.stderr)
            return 2
    except ConfigError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
