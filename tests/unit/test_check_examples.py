"""scripts/check_examples.py のテスト。

禁止パターンを含む入力は、このファイル自身が検査に引っかからないよう、実行時に組み立てる。
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_examples.py"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_examples", SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["check_examples"] = mod
    spec.loader.exec_module(mod)
    return mod


ce = _load()
ALLOWED = frozenset({"wikipedia.org", "github.com"})


def rules(text: str, path: str = "docs/x.md") -> list[str]:
    return [v.rule for v in ce.check_text(path, text, ALLOWED)]


def ip(*octets: int) -> str:
    return ".".join(str(o) for o in octets)


# ---- 17〜20 桁の ID ----


def test_long_id_fails() -> None:
    assert rules("id: " + "1" * 18) == ["id"]
    assert rules("id: " + "9" * 17) == ["id"]
    assert rules("id: " + "9" * 20) == ["id"]


def test_zero_padded_id_passes() -> None:
    assert rules('id: "' + "0" * 18 + '1"') == []
    assert rules("id: " + "0" * 10 + "1" * 8) == []


def test_short_or_overlong_digits_pass() -> None:
    assert rules("n: " + "1" * 16) == []
    assert rules("n: " + "1" * 21) == []
    assert rules("sha: " + "a" + "1" * 18) == []  # 英数字に挟まれた数字列は ID ではない


# ---- IP アドレス ----


@pytest.mark.parametrize(
    "addr",
    [ip(10, 0, 0, 5), ip(192, 168, 1, 10), ip(172, 16, 0, 1), ip(100, 64, 0, 1), ip(8, 8, 8, 8)],
)
def test_real_ipv4_fails(addr: str) -> None:
    assert rules(f"host: {addr}") == ["ip"]


@pytest.mark.parametrize(
    "addr", [ip(192, 0, 2, 7), ip(198, 51, 100, 9), ip(203, 0, 113, 200), ip(127, 0, 0, 1)]
)
def test_doc_ipv4_passes(addr: str) -> None:
    assert rules(f"host: {addr}") == []


def test_invalid_octets_and_versions_are_not_ips() -> None:
    assert rules("v: " + ip(999, 1, 1, 1)) == []
    assert rules("version 1.2.3") == []


def test_ipv6() -> None:
    assert rules("a: 2001:db8::1") == []
    assert rules("a: ::1") == []
    assert rules("a: fe80" + "::1") == ["ip"]
    assert rules("a: 2606:4700:4700:" + ":1111") == ["ip"]
    assert rules("time 12:30:45 is fine") == []


# ---- ドメイン ----


def test_unlisted_domain_fails() -> None:
    assert rules("host: " + "gpu01.lab.university.ac." + "jp") == ["domain"]
    assert rules("url: https://" + "lab-server" + ".internal") == ["domain"]


@pytest.mark.parametrize(
    "host",
    [
        "example.com",
        "llm.example.com",
        "example.org",
        "example.net",
        "wikipedia.org",
        "ja.wikipedia.org",
        "github.com",
    ],
)
def test_allowed_domains_pass(host: str) -> None:
    assert rules(f"url: https://{host}/x") == []


def test_allowlist_does_not_match_suffix_trick() -> None:
    assert rules("url: notgithub." + "com") == ["domain"]
    assert rules("url: github.com." + "evil" + ".com") == ["domain"]


def test_file_names_are_not_domains() -> None:
    assert rules("see README.md, pyproject.toml, os.path and config.yaml") == []


# ---- メールアドレス ----


def test_email() -> None:
    assert rules("mail: taro@" + "university.ac." + "jp") == ["email"]
    assert rules("mail: alice@example.com") == []
    assert rules("mail: alice@other." + "example.com") == ["email"]


# ---- トークン ----


def test_token_like_strings_fail() -> None:
    discord = "M" + "A" * 23 + "." + "b" * 6 + "." + "c" * 27
    assert "token" in rules(f"t: {discord}")
    assert "token" in rules("t: xox" + "b-" + "1" * 12)
    assert "token" in rules("t: AIza" + "x" * 35)
    assert "token" in rules("t: sk-" + "a" * 24)
    assert "token" in rules("-----BEGIN " + "PRIVATE KEY-----")


def test_token_env_names_pass() -> None:
    assert rules("token_env: LAB_DISCORD_TOKEN") == []


# ---- 絶対パス ----


@pytest.mark.parametrize(
    "path",
    ["/home/" + "taro/work", "/Users/" + "taro/work", "/mnt/" + "disk1/data", "/media/" + "usb"],
)
def test_real_paths_fail(path: str) -> None:
    assert rules(f"path: {path}") == ["path"]


@pytest.mark.parametrize(
    "path",
    ["/etc/tsumugi/<instance>/.env", "/var/lib/tsumugi/", "/data", "/config", "~/.config/tsumugi/"],
)
def test_common_paths_pass(path: str) -> None:
    assert rules(f"path: {path}") == []


def test_placeholder_paths_pass() -> None:
    assert rules("`/home/<名前>/`、`/mnt/...`") == []


# ---- Markdown の除外マーカー ----


def test_markers_skip_only_in_markdown() -> None:
    bad = ip(10, 0, 0, 5)
    text = f"<!-- check_examples: off -->\n{bad}\n<!-- check_examples: on -->\n{bad}\n"
    assert rules(text, "docs/x.md") == ["ip"]  # on の後の行だけ
    assert rules(text, "configs/a.example.yaml") == ["ip", "ip"]  # YAML では除外できない


def test_unbalanced_marker_fails() -> None:
    assert rules("<!-- check_examples: off -->\nhello\n") == ["marker"]


def test_marker_mention_in_prose_is_not_a_marker() -> None:
    assert rules("`<!-- check_examples: off -->` で囲む") == []


# ---- 許可リスト ----


def test_allowed_domains_requires_reason() -> None:
    with pytest.raises(ce.AllowListError):
        ce.load_allowed_domains("foo.example.org\n")
    with pytest.raises(ce.AllowListError):
        ce.load_allowed_domains("foo.example.org  #  \n")
    with pytest.raises(ce.AllowListError):
        ce.load_allowed_domains("not a domain  # reason\n")


def test_allowed_domains_parse() -> None:
    got = ce.load_allowed_domains("\n".join(["# comment", "", "Wikipedia" + ".org  # 公開情報"]))
    assert got == frozenset({"wikipedia.org"})


def test_repo_allowlist_matches_fetch_allowlist() -> None:
    root = SCRIPT.parent.parent
    allowed = ce.load_allowed_domains((root / "scripts" / "allowed_domains.txt").read_text("utf-8"))
    fetch = (root / "policy" / "fetch_allowlist.yaml").read_text("utf-8")
    domains = [
        ln.strip()[2:].split()[0] for ln in fetch.splitlines() if ln.strip().startswith("- ")
    ]
    assert domains
    assert set(domains) <= allowed


# ---- ファイル選択とマスク ----


def test_scope() -> None:
    assert ce.is_in_scope("configs/lab.example.yaml")
    assert ce.is_in_scope("docs/DESIGN.md")
    assert ce.is_in_scope("tests/unit/test_x.py")
    assert ce.is_in_scope("README.md")
    assert ce.is_in_scope("compose.yaml")
    assert not ce.is_in_scope("src/tsumugi/cli.py")
    assert not ce.is_in_scope("scripts/check_examples.py")


def test_violation_does_not_echo_value() -> None:
    secret = "AIza" + "y" * 35
    [v] = ce.check_text("README.md", f"k: {secret}", ALLOWED)
    assert secret not in v.render()


def test_unexpected_config_file_fails() -> None:
    got = ce.check_unexpected_configs(
        ["configs/lab.yaml", "configs/lab.example.yaml", "src/a.yaml"]
    )
    assert [v.path for v in got] == ["configs/lab.yaml"]


def test_run_checks_on_tmp_repo(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "allowed_domains.txt").write_text("github.com  # 例\n")
    (tmp_path / "docs" / "a.md").write_text("host: " + ip(10, 1, 2, 3) + "\n")
    (tmp_path / "docs" / "b.md").write_text("ok: https://github.com/x\n")
    (tmp_path / "docs" / "bin.md").write_bytes(b"\xff\xfe\x00")
    violations, checked = ce.run_checks(tmp_path, ["docs/a.md", "docs/b.md", "docs/bin.md"])
    assert [(v.path, v.rule) for v in violations] == [("docs/a.md", "ip")]
    assert checked == 2


def test_main_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert ce.main([str(SCRIPT.parent.parent / "README.md")]) == 0
    assert "OK" in capsys.readouterr().out


def test_repo_passes_its_own_check() -> None:
    """リポジトリ自身が検査を通ること(pre-commit / CI と同じ検査)。"""
    root = SCRIPT.parent.parent
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=root, capture_output=True, text=True, check=False
    )
    assert proc.returncode == 0, proc.stderr
