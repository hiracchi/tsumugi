"""承認レベル表と resolver(docs/DESIGN.md 4.2 節)。

原則: 表にないものは L4。判定できない、解析に失敗した、想定外の引数がある場合は、より高い
レベル(判定不能なら L4)に倒す。表の誤りで承認が外れないように、レベルの下限をコードでも持つ。
"""

from __future__ import annotations

import ipaddress
import os
import re
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import yaml

from tsumugi.core.safety import UnsafePathError, check_path, has_control_chars
from tsumugi.core.types import Level, ToolCall

MAX_URL_CHARS = 2000
MAX_QUERY_CHARS = 500


class PolicyError(Exception):
    """policy/ のファイルが読めない、または不正。"""


@dataclass(frozen=True)
class LevelDecision:
    level: Level
    reason: str  # 監査用


def _deny(reason: str) -> LevelDecision:
    return LevelDecision(Level.L4, reason)


# ---- YAML ----


class _StrictLoader(yaml.SafeLoader):
    """重複キーを拒否する(後勝ちで、レベルが黙って緩むのを防ぐ)。"""


def _strict_mapping(loader: _StrictLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise PolicyError(f"キーが重複しています: {key!r}")
        seen.add(key)
    return loader.construct_mapping(node, deep=True)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _strict_mapping)


def _read_policy(path: Path, section: str) -> Any:
    try:
        data = yaml.load(path.read_text(encoding="utf-8"), Loader=_StrictLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError, TypeError) as e:
        raise PolicyError(f"{path.name} を読めません: {e}") from e
    if not isinstance(data, dict) or set(data) != {"version", section}:
        raise PolicyError(f"{path.name}: version と {section} だけを書いてください")
    if type(data["version"]) is not int or data["version"] != 1:
        raise PolicyError(f"{path.name}: version は 1 にしてください")
    return data[section]


# ---- fetch ----

_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST_RE = re.compile(rf"(?:{_LABEL}\.)+(?:[a-z]{{2,}}|xn--[a-z0-9-]+)")
_LOCAL_SUFFIXES = (".local", ".localhost", ".localdomain", ".internal", ".lan", ".corp", ".home",
                   ".home.arpa", ".intranet")  # fmt: skip


_EMBEDDED_IPV4 = tuple(
    # 文書の検査で IP アドレスとみなされないように、(先頭の 16 ビット列, プレフィックス長) で持つ
    ipaddress.IPv6Network((int.from_bytes(bytes.fromhex(head).ljust(16, b"\0")), length))
    for head, length in (
        ("0064ff9b", 96),  # NAT64(well-known)
        ("0064ff9b0001", 48),  # NAT64(ローカル用)
        ("2002", 16),  # 6to4
        ("20010000", 32),  # Teredo
        ("00000000000000000000ffff", 96),  # IPv4-mapped
        ("0000000000000000ffff0000", 96),  # IPv4-translated
        ("00", 96),  # IPv4-compatible
    )
)


def is_blocked_address(address: str) -> bool:
    """名前解決した結果の IP アドレスへの接続を拒否すべきか(fetch の実行側が使う)。

    IPv4 を埋め込む IPv6(NAT64、6to4、Teredo、IPv4-mapped など)は、中の IPv4 が内部の
    アドレスになりうるので、まとめて拒否する。
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if any(ip in network for network in _EMBEDDED_IPV4):
        return True
    return not ip.is_global or ip.is_multicast


class FetchPolicy:
    """fetch の許可ドメインと、URL・リダイレクト先ごとの判定。"""

    def __init__(self, domains: Iterable[str]) -> None:
        self.domains = frozenset(domains)
        for domain in self.domains:
            if not isinstance(domain, str) or not _HOST_RE.fullmatch(domain):
                raise PolicyError(f"許可ドメインの形式が不正です: {domain!r}")

    @classmethod
    def load(cls, path: Path) -> FetchPolicy:
        domains = _read_policy(path, "domains")
        if not isinstance(domains, list) or not all(isinstance(d, str) for d in domains):
            raise PolicyError(f"{path.name}: domains は文字列の一覧にしてください")
        return cls(domains)

    def evaluate(self, url: object) -> LevelDecision:
        if not isinstance(url, str) or not url:
            return _deny("fetch: URL が文字列ではない")
        if len(url) > MAX_URL_CHARS:
            return _deny("fetch: URL が長すぎる")
        if has_control_chars(url) or "\\" in url or any(c.isspace() for c in url):
            return _deny("fetch: URL に使えない文字がある")
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return _deny("fetch: URL を解析できない")
        if parts.scheme != "https":
            return _deny("fetch: https ではない")
        netloc = parts.netloc
        if not netloc.isascii() or "@" in netloc or "[" in netloc:
            return _deny("fetch: ユーザー情報付き、IPv6 直指定、または非 ASCII のホスト")
        host = netloc.partition(":")[0].lower()
        if len(host) > 253 or not _HOST_RE.fullmatch(host):
            # IP アドレス(10 進や 16 進の表記を含む)、単一ラベル(localhost など)もここで落ちる
            return _deny("fetch: ホスト名が不正、または IP アドレスの直接指定")
        if host.endswith(_LOCAL_SUFFIXES):
            return _deny("fetch: ローカルのホスト名")
        if len(parts.query) > MAX_QUERY_CHARS:
            return _deny("fetch: クエリ文字列が長すぎる")
        if port not in (None, 443):
            return LevelDecision(Level.L3, "fetch: 既定以外のポート")
        if any(host == d or host.endswith("." + d) for d in self.domains):
            return LevelDecision(Level.L1, "fetch: 許可ドメイン内")
        return LevelDecision(Level.L3, "fetch: 許可ドメイン外")

    def check_redirect(self, current_url: str, location: str) -> tuple[str, LevelDecision]:
        """リダイレクト先の URL と、その判定を返す。"""
        try:
            target = urljoin(current_url, location)
        except ValueError:
            return location, _deny("fetch: リダイレクト先を解析できない")
        # urljoin は改行などを取り除くので、元の文字列も調べる
        if has_control_chars(location) or "\\" in location:
            return target, _deny("fetch: リダイレクト先に使えない文字がある")
        return target, self.evaluate(target)

    def may_follow(self, current_url: str, location: str) -> str | None:
        """承認なしで追ってよいリダイレクト先(L1)なら URL を返す。それ以外は None。

        L3 の承認は、承認した URL にだけ有効。None の場合は追わずに、新しい fetch の呼び出し
        として判定し直す。
        """
        target, decision = self.check_redirect(current_url, location)
        return target if decision.level == Level.L1 else None


# ---- レベル表 ----

_TOOL_KEY_RE = re.compile(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_LEVEL_NAMES = {level.name: level for level in Level}
_RESOLVER_TOOLS = {
    "fs_write": "filesystem.write_file",
    "fs_move": "filesystem.move_file",
    "fetch_url": "fetch.fetch",
    "ssh_command": "ssh.exec",
}
# 固定のレベルを書く場合の下限(resolver を使わない場合に、これより緩くできない)
_MIN_LEVELS = {
    "filesystem.write_file": Level.L3,
    "filesystem.edit_file": Level.L3,
    "filesystem.move_file": Level.L3,
    "fetch.fetch": Level.L3,
    "ssh.exec": Level.L3,
    "sftp.upload": Level.L3,
    "code-interpreter.run": Level.L2,
    "memory.delete_entities": Level.L2,
    "memory.delete_observations": Level.L2,
    "memory.delete_relations": Level.L2,
    # Agent Hub の操作(docs/AGENT_HUB.md 5.2 節)
    "hub.start_session": Level.L3,
    "hub.resume_session": Level.L3,
    "hub.relay_approval": Level.L3,
    "hub.send": Level.L1,
    "hub.answer": Level.L1,
    "hub.interrupt": Level.L1,
    "hub.stop": Level.L1,
    "hub.close": Level.L1,
    "hub.deny_approval": Level.L1,
}

# Agent Hub の操作の名前空間。LLM のツール呼び出し(`resolve`、`may_allow`)からは使えない
_HUB_SERVER = "hub"

# filesystem のツールごとの (パスの引数, そのほかに許す引数)。ここにないツールは L4
_FS_ARGS: dict[str, tuple[tuple[str, ...], frozenset[str]]] = {
    "filesystem.read_text_file": (("path",), frozenset({"head", "tail"})),
    "filesystem.list_directory": (("path",), frozenset()),
    "filesystem.directory_tree": (("path",), frozenset({"excludePatterns", "depth"})),
    "filesystem.search_files": (("path",), frozenset({"pattern", "excludePatterns"})),
    "filesystem.get_file_info": (("path",), frozenset()),
    "filesystem.create_directory": (("path",), frozenset()),
    "filesystem.move_file": (("source", "destination"), frozenset()),
    "filesystem.write_file": (("path",), frozenset({"content"})),
    "filesystem.edit_file": (("path",), frozenset({"edits", "dryRun"})),
}
_FETCH_ARGS: dict[str, type] = {"max_length": int, "start_index": int, "raw": bool}


@dataclass(frozen=True)
class _Entry:
    level: Level | None = None
    resolver: str | None = None


def _parse_entry(name: str, value: Any) -> _Entry:
    if isinstance(value, str):
        level = _LEVEL_NAMES.get(value)
        if level is None:
            raise PolicyError(f"{name}: レベルは L0〜L4 で書いてください: {value!r}")
        if level < _MIN_LEVELS.get(name, Level.L0):
            raise PolicyError(f"{name}: {_MIN_LEVELS[name].name} より緩くできません")
        return _Entry(level=level)
    if isinstance(value, dict) and set(value) == {"resolver"}:
        resolver = value["resolver"]
        if not isinstance(resolver, str) or _RESOLVER_TOOLS.get(resolver) != name:
            raise PolicyError(f"{name}: resolver {resolver!r} は使えません")
        return _Entry(resolver=resolver)
    raise PolicyError(f"{name}: 値はレベルか {{resolver: 名前}} にしてください")


class ToolLevels:
    def __init__(self, tools: Mapping[str, Any], fetch: FetchPolicy) -> None:
        self.fetch = fetch
        self._entries: dict[str, _Entry] = {}
        for name, value in tools.items():
            if not isinstance(name, str) or not _TOOL_KEY_RE.fullmatch(name):
                raise PolicyError(f"ツール名は `<server>.<tool>` の形式にしてください: {name!r}")
            self._entries[name] = _parse_entry(name, value)
        if not self._entries:
            raise PolicyError("ツールが 1 つもありません")

    @classmethod
    def load(cls, levels_path: Path, fetch_allowlist_path: Path) -> ToolLevels:
        tools = _read_policy(levels_path, "tools")
        if not isinstance(tools, dict):
            raise PolicyError(f"{levels_path.name}: tools はマッピングにしてください")
        return cls(tools, FetchPolicy.load(fetch_allowlist_path))

    def known_tools(self) -> set[str]:
        return set(self._entries)

    def usable_servers(self) -> set[str]:
        """L4 以外になりうるツールが 1 つ以上ある server の名前。"""
        return {
            name.partition(".")[0]
            for name, e in self._entries.items()
            # ssh_command は M3 まで常に L4
            if e.level != Level.L4 and e.resolver != "ssh_command"
        } - {_HUB_SERVER}

    def _lookup(self, call: ToolCall) -> _Entry | None:
        server, _, tool = call.name.partition(".")
        if server != call.server or not tool or "." in tool or "*" in tool:
            return None
        return self._entries.get(call.name)

    def may_allow(self, name: str) -> bool:
        """引数しだいで L4 以外になりうるツールか(LLM に見せる一覧の判定に使う)。"""
        server = name.partition(".")[0]
        entry = self._lookup(ToolCall(server, name, {}))
        if server == _HUB_SERVER:
            return False
        if entry is None or entry.level == Level.L4 or entry.resolver == "ssh_command":
            return False
        return server != "filesystem" or name in _FS_ARGS

    def hub_level(self, operation: str) -> Level:
        """Agent Hub の操作のレベル。表にないものは L4。`HubService` だけが使う。"""
        entry = self._lookup(ToolCall(_HUB_SERVER, operation, {}))
        return Level.L4 if entry is None or entry.level is None else entry.level

    def table_tools(self, server: str) -> set[str]:
        """レベル表に名前を挙げている、`server` のツール。"""
        return {n for n in self._entries if n.startswith(f"{server}.")}

    def normalize(self, call: ToolCall, *, workspace: Path) -> ToolCall:
        """filesystem のパス引数を、作業ディレクトリ基準の絶対パスにする。

        サーバー側の相対パスの解釈に依存せず、判定、承認、実行が同じパスを指すようにする。
        不正なパスはそのまま残す(`resolve` が L4 にする)。
        """
        spec = _FS_ARGS.get(call.name)
        if spec is None:
            return call
        arguments = dict(call.arguments)
        for key in spec[0]:
            if key in arguments:
                try:
                    arguments[key] = str(check_path(arguments[key], workspace))
                except UnsafePathError:
                    continue
        return replace(call, arguments=arguments)

    def resolve(self, call: ToolCall, *, workspace: Path) -> LevelDecision:
        """呼び出しの承認レベルを決める。例外は L4 にする。"""
        try:
            return self._resolve(call, workspace)
        except UnsafePathError as e:
            return _deny(f"パス: {e}")
        except Exception as e:  # 判定に失敗したら禁止する
            return _deny(f"判定に失敗: {type(e).__name__}")

    def _resolve(self, call: ToolCall, workspace: Path) -> LevelDecision:
        if call.server == _HUB_SERVER:
            return _deny("hub の操作はツールとして呼べない")
        entry = self._lookup(call)
        if entry is None:
            return _deny("レベル表にないツール")
        paths: dict[str, Path] = {}
        if call.server == "filesystem":
            spec = _FS_ARGS.get(call.name)
            if spec is None:
                return _deny("引数の検査方法がない filesystem のツール")
            path_keys, others = spec
            if set(call.arguments) - set(path_keys) - others:
                return _deny("想定外の引数")
            if "depth" in call.arguments:  # directory_tree の読む深さ。正の整数だけ
                depth = call.arguments["depth"]
                if type(depth) is not int or depth < 1:  # bool は int の派生なので type で見る
                    return _deny("depth は正の整数にしてください")
            paths = {k: check_path(call.arguments.get(k), workspace) for k in path_keys}
        if entry.level is not None:
            return LevelDecision(entry.level, "レベル表")
        resolvers: dict[str, Callable[[], LevelDecision]] = {
            "fs_write": lambda: self._resolve_write(call, paths["path"]),
            "fs_move": lambda: self._resolve_move(paths["destination"]),
            "fetch_url": lambda: self._resolve_fetch(call),
            "ssh_command": lambda: _deny("ssh は未実装(M3)"),
        }
        return resolvers[entry.resolver or ""]()

    def _resolve_write(self, call: ToolCall, target: Path) -> LevelDecision:
        if not isinstance(call.arguments.get("content"), str):
            return _deny("fs_write: content が文字列ではない")
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            return LevelDecision(Level.L1, "fs_write: 新規作成")
        if not stat.S_ISREG(st.st_mode):
            return _deny("fs_write: 通常のファイルではない")
        return LevelDecision(Level.L3, "fs_write: 上書き")

    def _resolve_move(self, destination: Path) -> LevelDecision:
        try:
            os.lstat(destination)
        except FileNotFoundError:
            return LevelDecision(Level.L1, "fs_move: 移動先は新規")
        return LevelDecision(Level.L3, "fs_move: 移動先が存在する(上書きになりうる)")

    def _resolve_fetch(self, call: ToolCall) -> LevelDecision:
        for key, value in call.arguments.items():
            if key != "url" and type(value) is not _FETCH_ARGS.get(key):
                return _deny("fetch: 想定外の引数")
        return self.fetch.evaluate(call.arguments.get("url"))
