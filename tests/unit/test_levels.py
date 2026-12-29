from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from tsumugi.core.levels import FetchPolicy, PolicyError, ToolLevels, is_blocked_address
from tsumugi.core.policy import default_policy_dir, load_tool_levels
from tsumugi.core.types import Level, ToolCall

LEVELS = load_tool_levels()
TABLE = yaml.safe_load((default_policy_dir() / "tool_levels.yaml").read_text())["tools"]


def call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(name.partition(".")[0], name, arguments)


def level(c: ToolCall, workspace: Path) -> Level:
    return LEVELS.resolve(c, workspace=workspace).level


PATH_ARGS = {
    "filesystem.move_file": {"source": "a", "destination": "b"},
}


@pytest.mark.parametrize(
    "name", [n for n, v in TABLE.items() if isinstance(v, str) and not n.startswith("hub.")]
)
def test_every_fixed_entry(tmp_path: Path, name: str) -> None:
    args = PATH_ARGS.get(name, {"path": "a"}) if name.startswith("filesystem.") else {}
    assert level(call(name, **args), tmp_path) == Level[TABLE[name]]


@pytest.mark.parametrize(
    "name",
    [
        "filesystem.read_multiple_files",
        "filesystem.read_media_file",
        "filesystem.list_allowed_directories",
        "shell.exec",
        "memory.unknown",
        "wikipedia.a.b",
        "wikipedia.*",
        "wikipedia.",
        "wikipedia.added_by_update",
        "wikipedia.wikipedia_get_article",
    ],
)
def test_unlisted_is_forbidden(tmp_path: Path, name: str) -> None:
    assert level(call(name, path="a"), tmp_path) == Level.L4


def test_server_name_cannot_be_spoofed(tmp_path: Path) -> None:
    spoof = ToolCall("wikipedia", "filesystem.edit_file", {"path": "a"})
    assert level(spoof, tmp_path) == Level.L4


def test_write_new_is_l1_and_overwrite_is_l3(tmp_path: Path) -> None:
    c = call("filesystem.write_file", path="a.txt", content="x")
    assert level(c, tmp_path) == Level.L1
    (tmp_path / "a.txt").write_text("old")
    assert level(c, tmp_path) == Level.L3
    (tmp_path / "d").mkdir()
    assert level(call("filesystem.write_file", path="d", content="x"), tmp_path) == Level.L4


def test_move_onto_existing_is_l3(tmp_path: Path) -> None:
    c = call("filesystem.move_file", source="a", destination="b")
    assert level(c, tmp_path) == Level.L1
    (tmp_path / "b").write_text("x")
    assert level(c, tmp_path) == Level.L3


@pytest.mark.parametrize(
    "arguments",
    [
        {"path": "a"},
        {"path": "a", "content": 1},
        {"path": "a", "content": "x", "mode": "append"},
        {"content": "x"},
        {"path": ["a"], "content": "x"},
        {"path": "", "content": "x"},
        {"path": "../other/a", "content": "x"},
        {"path": "~/a", "content": "x"},
        {"path": "a\nb", "content": "x"},
        {"path": "a" * 300, "content": "x"},
    ],
)
def test_write_unexpected_arguments(tmp_path: Path, arguments: dict[str, Any]) -> None:
    assert level(ToolCall("filesystem", "filesystem.write_file", arguments), tmp_path) == Level.L4


def test_paths_outside_workspace_and_symlinks(tmp_path: Path) -> None:
    workspace = tmp_path / "w"
    workspace.mkdir()
    (tmp_path / "secret").write_text("s")
    (workspace / "link").symlink_to(tmp_path)
    (workspace / "dangling").symlink_to(tmp_path / "nothing")
    for path in (str(tmp_path / "secret"), "link/secret", "link", "dangling"):
        assert level(call("filesystem.read_text_file", path=path), workspace) == Level.L4
    moved = call("filesystem.move_file", source="a", destination=str(tmp_path / "x"))
    assert level(moved, workspace) == Level.L4
    assert level(call("filesystem.read_text_file", path="ok"), workspace) == Level.L0


def test_normalize_makes_paths_absolute(tmp_path: Path) -> None:
    normalized = LEVELS.normalize(call("filesystem.read_text_file", path="./a"), workspace=tmp_path)
    assert normalized.arguments["path"] == str(tmp_path.resolve() / "a")
    bad = call("filesystem.read_text_file", path="../a")
    assert LEVELS.normalize(bad, workspace=tmp_path).arguments["path"] == "../a"


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/hiracchi/tsumugi",
        "https://ja.wikipedia.org/wiki/日本",
        "https://ARXIV.org:443/abs/1",
    ],
)
def test_fetch_allowed(tmp_path: Path, url: str) -> None:
    assert level(call("fetch.fetch", url=url), tmp_path) == Level.L1


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a",
        "https://evil" + "github.com/",
        "https://github.com.example.com/",
        "https://github.com:8443/",
    ],
)
def test_fetch_outside_allowlist_needs_admin(tmp_path: Path, url: str) -> None:
    assert level(call("fetch.fetch", url=url), tmp_path) == Level.L3


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/",
        "file:///etc/passwd",
        "https://127.0.0.1/",
        "https://192.0.2.1/",
        "https://2130706433/",
        "https://0x7f.0x1/",
        "https://[::1]/",
        "https://localhost/",
        "https://printer." + "local/",
        "https://db." + "internal/",
        "https://user" + "@github.com/",
        "https://user:pw" + "@github.com/",
        "https://github.com\\@example.com/",
        "https://github.com./",
        "https://git%68ub.example.com/",
        "https://gıthub.com/",
        "https://github.com:99999/",
        "https://github.com/a b",
        "https://github.com/\n",
        "https:/github.com/",
        "https://github.com/?q=" + "a" * 501,
        "https://github.com/" + "a" * 2000,
        "",
        None,
        1,
    ],
)
def test_fetch_forbidden(tmp_path: Path, url: object) -> None:
    assert level(call("fetch.fetch", url=url), tmp_path) == Level.L4


def test_fetch_extra_arguments(tmp_path: Path) -> None:
    url = "https://github.com/"
    ok = call("fetch.fetch", url=url, max_length=10, start_index=0, raw=True)
    assert level(ok, tmp_path) == Level.L1
    assert level(call("fetch.fetch", url=url, headers={}), tmp_path) == Level.L4
    assert level(call("fetch.fetch", url=url, raw="yes"), tmp_path) == Level.L4


def test_redirects_are_checked_each_time() -> None:
    fetch = LEVELS.fetch
    start = "https://github.com/a"
    assert fetch.may_follow(start, "/b") == "https://github.com/b"
    assert fetch.may_follow(start, "https://docs.python.org/3/") is not None
    for location in (
        "https://example.com/",
        "//example.com/x",
        "http://github.com/",
        "https://127.0.0.1/",
        "https://github.com/\nx",
    ):
        assert fetch.may_follow(start, location) is None
    assert fetch.check_redirect(start, "https://example.com/")[1].level == Level.L3
    assert fetch.check_redirect("https://[", "a")[1].level == Level.L4


def test_blocked_addresses() -> None:
    private = [".".join(p) for p in (("10", "0", "0", "1"), ("169", "254", "169", "254"))]
    for address in (*private, "127.0.0.1", "::1", "not-an-ip", "192.0.2.1"):
        assert is_blocked_address(address)
    public = ":".join(("2606", "4700", "4700", "", "1111"))
    assert not is_blocked_address(public)


def test_ssh_is_forbidden_in_m1(tmp_path: Path) -> None:
    assert level(call("ssh.exec", command="ls"), tmp_path) == Level.L4
    assert "ssh" not in LEVELS.usable_servers()


def test_code_interpreter_and_memory_delete(tmp_path: Path) -> None:
    assert level(call("code-interpreter.run", code="1"), tmp_path) == Level.L2
    assert level(call("memory.delete_entities"), tmp_path) == Level.L2
    assert not any("*" in n for n in LEVELS.known_tools())


def test_resolver_failure_is_forbidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(url: object) -> None:
        raise RuntimeError("x")

    levels = load_tool_levels()
    monkeypatch.setattr(levels.fetch, "evaluate", boom)
    decision = levels.resolve(call("fetch.fetch", url="https://github.com/"), workspace=tmp_path)
    assert decision.level == Level.L4


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("filesystem.edit_file", "L0"),
        ("filesystem.edit_file", "L2"),
        ("filesystem.write_file", "L1"),
        ("filesystem.move_file", "L1"),
        ("ssh.exec", "L1"),
        ("sftp.upload", "L1"),
        ("fetch.fetch", "L1"),
        ("code-interpreter.run", "L0"),
        ("memory.delete_entities", "L1"),
        ("filesystem.edit_file", {"resolver": "fs_write"}),
        ("wikipedia.search", {"resolver": "nothing"}),
        ("filesystem.write_file", {"resolver": "fs_write", "level": "L0"}),
        ("filesystem.*", "L0"),
        ("ssh.*", "L0"),
        ("wikipedia.*", "L1"),
        ("wikipedia.*", "L0"),
        ("*", "L0"),
        ("memory.open_nodes", "allow"),
        ("memory.open_nodes", 0),
    ],
)
def test_policy_cannot_loosen(name: str, value: object) -> None:
    with pytest.raises(PolicyError):
        ToolLevels({name: value}, FetchPolicy([]))


@pytest.mark.parametrize(
    "text",
    [
        "version: 1\ntools: {a.b: L3, a.b: L0}\n",
        "version: 2\ntools: {a.b: L0}\n",
        "version: true\ntools: {a.b: L0}\n",
        "version: 1\ntools: {}\n",
        "version: 1\ntools: [a.b]\n",
        "version: 1\ntools: {a.b: L0}\nextra: 1\n",
        "version: 1\ntools: {? [a] : L0}\n",
        ": :\n",
    ],
)
def test_invalid_levels_file(tmp_path: Path, text: str) -> None:
    (tmp_path / "t.yaml").write_text(text)
    (tmp_path / "f.yaml").write_text("version: 1\ndomains: [github.com]\n")
    with pytest.raises(PolicyError):
        ToolLevels.load(tmp_path / "t.yaml", tmp_path / "f.yaml")


@pytest.mark.parametrize(
    "domains", ["[org]", "['*.github.com']", "[1]", "github.com", "[Example.COM]"]
)
def test_invalid_allowlist(tmp_path: Path, domains: str) -> None:
    (tmp_path / "f.yaml").write_text(f"version: 1\ndomains: {domains}\n")
    with pytest.raises(PolicyError):
        FetchPolicy.load(tmp_path / "f.yaml")
    with pytest.raises(PolicyError):
        FetchPolicy.load(tmp_path / "missing.yaml")


@pytest.mark.parametrize("depth", [1, 2, 100])
def test_directory_tree_depth_is_allowed(tmp_path: Path, depth: int) -> None:
    c = call("filesystem.directory_tree", path=".", depth=depth)
    assert level(c, tmp_path) == Level.L0


@pytest.mark.parametrize("depth", [0, -1, 1.0, 1.5, "1", True, False, None, [1], {}])
def test_directory_tree_depth_must_be_a_positive_integer(tmp_path: Path, depth: object) -> None:
    c = call("filesystem.directory_tree", path=".", depth=depth)
    assert level(c, tmp_path) == Level.L4


def test_depth_does_not_widen_paths_or_other_tools(tmp_path: Path) -> None:
    outside = call("filesystem.directory_tree", path="..", depth=1)
    assert level(outside, tmp_path) == Level.L4
    other = call("filesystem.list_directory", path=".", depth=1)
    assert level(other, tmp_path) == Level.L4
