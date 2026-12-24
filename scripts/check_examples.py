#!/usr/bin/env python3
"""例の設定・文書に、実在しうる値(ID、IP、ドメイン、メール、トークン、実パス)が入っていないか見る。

docs/DESIGN.md 7.4 節の「ダミー値の検査」の実装。pre-commit と CI の両方から呼ぶ。

使い方:
    python scripts/check_examples.py            # git の追跡中と、未追跡で無視されていないファイル
    python scripts/check_examples.py FILE ...   # 指定したファイルだけ検査(pre-commit 用)

終了コード: 0 = 問題なし、1 = 違反あり、2 = 実行エラー(許可リストの書式違反など)。
違反の表示では、検出した値を全文では出さない(CI のログは公開されるため)。
"""

from __future__ import annotations

import fnmatch
import ipaddress
import re
import subprocess
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

REPO_ROOT = Path(__file__).resolve().parent.parent
ALLOWED_DOMAINS_FILE = Path("scripts") / "allowed_domains.txt"

# 検査対象(リポジトリのルートからの相対パス。POSIX 形式)
SCOPE_PATTERNS: tuple[str, ...] = (
    "configs/*.example.yaml",
    "compose.yaml",
    "docs/*",
    "README.md",
    "policy/*",
    "tests/*",
)

MARKER_OFF = "<!-- check_examples: off -->"
MARKER_ON = "<!-- check_examples: on -->"

# 例や文書で使ってよいドメイン(RFC 2606 の予約ドメイン)
BUILTIN_ALLOWED_DOMAINS: frozenset[str] = frozenset({"example.com", "example.org", "example.net"})
# ドメイン検査の対象にする末尾ラベル(`.md` や `.py` などのファイル名を誤検出しないため限定する)
CHECKED_TLDS: frozenset[str] = frozenset(
    {
        "com", "net", "org", "edu", "gov", "mil", "int", "info", "biz", "io", "dev", "app",
        "ai", "co", "jp", "uk", "de", "fr", "cn", "kr", "us", "ru", "eu", "ca", "au", "tw",
        "xyz", "cloud", "online", "site", "tech", "local", "internal", "lan", "corp", "home",
    }
)  # fmt: skip

ALLOWED_IPV4_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24")
)
ALLOWED_IPV4_ADDRESSES = frozenset({ipaddress.ip_address("127.0.0.1")})
ALLOWED_IPV6_NETWORK = ipaddress.ip_network("2001:db8::/32")
ALLOWED_IPV6_ADDRESSES = frozenset({ipaddress.ip_address("::1")})

RE_LONG_ID = re.compile(r"(?<!\w)\d{17,20}(?!\w)")
RE_ZERO_PADDED_ID = re.compile(r"0{10,}\d*")
RE_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w]|\.\d)")
RE_IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
RE_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})")
RE_HOSTNAME = re.compile(
    r"(?<![\w.@-])((?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+([A-Za-z]{2,}))(?![\w-])"
)
RE_ABS_PATH = re.compile(
    r"(?<![\w.~$-])/(?:home|Users|mnt|media|Volumes|root)(?:/[^\s'\"`)>\],;]*)?(?![\w])"
)
TOKEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Discord トークン形式", re.compile(r"[MNO][A-Za-z\d_-]{23,25}\.[\w-]{6}\.[\w-]{27,}")),
    ("Slack トークン形式", re.compile(r"xox[abprs]-[0-9A-Za-z-]{10,}")),
    ("Google API キー形式", re.compile(r"AIza[0-9A-Za-z_-]{35}")),
    ("sk- 形式の API キー", re.compile(r"(?<![\w-])sk-[A-Za-z0-9_-]{20,}")),
    ("PEM ヘッダ", re.compile(r"-----BEGIN [A-Z ]+-----")),
)


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    message: str
    sample: str

    def render(self) -> str:
        return f"{self.path}:{self.line}: [{self.rule}] {self.message} ({self.sample})"


class AllowListError(Exception):
    """scripts/allowed_domains.txt の書式違反。"""


def mask(value: str) -> str:
    """検出した値を全文では出さない(先頭 3 文字と長さだけ)。"""
    return f"{value[:3]}…(長さ {len(value)})"


def load_allowed_domains(text: str) -> frozenset[str]:
    """`ドメイン  # 理由` の形式の許可リストを読む。理由のない行は AllowListError。"""
    domains: set[str] = set()
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        domain, sep, reason = line.partition("#")
        domain = domain.strip().lower()
        if not sep or not reason.strip():
            raise AllowListError(f"{ALLOWED_DOMAINS_FILE}:{lineno}: 行末に `# 理由` が必要です")
        if not re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", domain):
            raise AllowListError(f"{ALLOWED_DOMAINS_FILE}:{lineno}: ドメインの形式が不正です")
        domains.add(domain)
    return frozenset(domains)


def is_in_scope(rel_path: str) -> bool:
    return any(fnmatch.fnmatchcase(rel_path, pat) for pat in SCOPE_PATTERNS)


def _domain_allowed(host: str, allowed: frozenset[str]) -> bool:
    host = host.lower()
    return any(host == d or host.endswith("." + d) for d in allowed | BUILTIN_ALLOWED_DOMAINS)


def _ipv4_allowed(addr: ipaddress.IPv4Address) -> bool:
    return addr in ALLOWED_IPV4_ADDRESSES or any(addr in n for n in ALLOWED_IPV4_NETWORKS)


def _ipv6_allowed(addr: ipaddress.IPv6Address) -> bool:
    return addr in ALLOWED_IPV6_ADDRESSES or addr in ALLOWED_IPV6_NETWORK


def _is_placeholder_path(path: str) -> bool:
    """`/home/<名前>/`、`/mnt/...`、`/home/$USER` のような、実在しない書き方か。"""
    parts = [p for p in path.split("/") if p]
    rest = parts[1:]
    if not rest:
        return True  # `/home` と書いただけ(ディレクトリ名の言及)
    first = rest[0]
    return bool(re.fullmatch(r"<[^/]*|\.\.\.|…|\*|\$\{?\w+\}?", first))


def check_text(
    rel_path: str,
    text: str,
    allowed_domains: frozenset[str],
) -> list[Violation]:
    """1 つのファイルの本文を検査して、違反の一覧を返す。"""
    violations: list[Violation] = []
    is_markdown = rel_path.lower().endswith(".md")
    skipping = False
    skip_started = 0

    def add(lineno: int, rule: str, message: str, value: str) -> None:
        violations.append(Violation(rel_path, lineno, rule, message, mask(value)))

    for lineno, line in enumerate(text.splitlines(), start=1):
        if is_markdown:
            if line.strip() == MARKER_OFF:
                skipping, skip_started = True, lineno
                continue
            if line.strip() == MARKER_ON:
                skipping = False
                continue
        if skipping:
            continue

        for m in RE_LONG_ID.finditer(line):
            if not RE_ZERO_PADDED_ID.fullmatch(m.group()):
                add(lineno, "id", "17〜20 桁の数字(ID らしい値)。0 埋めのダミー値にする", m.group())

        for m in RE_IPV4.finditer(line):
            try:
                v4 = ipaddress.IPv4Address(m.group())
            except ValueError:
                continue
            if not _ipv4_allowed(v4):
                add(lineno, "ip", "文書用の範囲以外の IP アドレス", m.group())

        for m in RE_IPV6.finditer(line):
            try:
                v6 = ipaddress.IPv6Address(m.group())
            except ValueError:
                continue
            if not _ipv6_allowed(v6):
                add(lineno, "ip", "文書用の範囲(2001:db8::/32)以外の IPv6 アドレス", m.group())

        email_spans: list[tuple[int, int]] = []
        for m in RE_EMAIL.finditer(line):
            email_spans.append(m.span())
            domain = m.group(1).lower()
            if domain != "example.com":
                add(lineno, "email", "メールアドレスは @example.com のみ", m.group())

        for m in RE_HOSTNAME.finditer(line):
            if any(s <= m.start() < e for s, e in email_spans):
                continue
            host, tld = m.group(1), m.group(2).lower()
            if tld not in CHECKED_TLDS:
                continue
            if not _domain_allowed(host, allowed_domains):
                add(lineno, "domain", "許可していないドメイン・ホスト名", host)

        for m in RE_ABS_PATH.finditer(line):
            if not _is_placeholder_path(m.group()):
                add(
                    lineno,
                    "path",
                    "実在しうる絶対パス(/etc/tsumugi/ などの共通の形にする)",
                    m.group(),
                )

        for label, pat in TOKEN_PATTERNS:
            for m in pat.finditer(line):
                add(lineno, "token", f"トークンらしい文字列: {label}", m.group())

    if skipping:
        violations.append(
            Violation(
                rel_path,
                skip_started,
                "marker",
                "`check_examples: off` に対応する `on` がない",
                "-",
            )
        )
    return violations


def check_unexpected_configs(rel_paths: Iterable[str]) -> list[Violation]:
    """configs/ には *.example.yaml だけを置く。"""
    out: list[Violation] = []
    for p in rel_paths:
        pp = PurePosixPath(p)
        if pp.parent.as_posix() != "configs":
            continue
        if pp.suffix in {".yaml", ".yml", ".env", ".json", ".toml"} and not pp.name.endswith(
            ".example.yaml"
        ):
            out.append(
                Violation(p, 0, "configs", "configs/ に置けるのは *.example.yaml だけ", pp.name)
            )
    return out


def list_repo_files(root: Path) -> list[str]:
    """git で追跡中のファイルと、未追跡で無視されていないファイルを返す。"""
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        capture_output=True,
    )
    return [p for p in result.stdout.decode("utf-8").split("\0") if p]


def _normalize(arg: str, root: Path) -> str | None:
    p = Path(arg)
    if p.is_absolute():
        try:
            p = p.relative_to(root)
        except ValueError:
            return None
    return PurePosixPath(*p.parts).as_posix()


def run_checks(root: Path, files: Sequence[str] | None) -> tuple[list[Violation], int]:
    """検査を実行して (違反の一覧, 検査したファイル数) を返す。"""
    allowed_file = root / ALLOWED_DOMAINS_FILE
    allowed = (
        load_allowed_domains(allowed_file.read_text(encoding="utf-8"))
        if allowed_file.exists()
        else frozenset()
    )
    if files is None:
        rel_paths = list_repo_files(root)
    else:
        rel_paths = [r for r in (_normalize(f, root) for f in files) if r is not None]

    violations = check_unexpected_configs(rel_paths)
    checked = 0
    for rel in sorted(set(rel_paths)):
        if not is_in_scope(rel):
            continue
        path = root / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # バイナリは対象外
        checked += 1
        violations.extend(check_text(rel, text, allowed))
    return violations, checked


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        violations, checked = run_checks(REPO_ROOT, args or None)
    except AllowListError as e:
        print(f"エラー: {e}", file=sys.stderr)
        return 2
    except subprocess.CalledProcessError as e:
        print(f"エラー: git の実行に失敗しました: {e}", file=sys.stderr)
        return 2
    for v in violations:
        print(v.render(), file=sys.stderr)
    if violations:
        print(f"check_examples: {len(violations)} 件の違反があります", file=sys.stderr)
        return 1
    print(f"check_examples: OK({checked} ファイルを検査)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
