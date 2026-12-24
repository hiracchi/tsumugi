from __future__ import annotations

from typing import Any

import pytest

from tsumugi.config.profiles import apply_profile_defaults, profile_defaults


@pytest.mark.parametrize(
    ("profile", "self_approval", "isolation", "cloud_approval", "fallback", "notify"),
    [
        ("personal", True, "user", False, True, False),
        ("research", True, "user", False, True, False),
        ("lab", False, "user_thread", True, False, True),
    ],
)
def test_profile_table(
    profile: str,
    self_approval: bool,
    isolation: str,
    cloud_approval: bool,
    fallback: bool,
    notify: bool,
) -> None:
    d = profile_defaults(profile)
    assert d[("approval", "allow_self_approval")] is self_approval
    assert d[("history", "isolation")] == isolation
    assert d[("llm", "cloud_requires_admin_approval")] is cloud_approval
    assert d[("llm", "allow_cloud_fallback")] is fallback
    assert d[("bodylog", "notify_members")] is notify


def test_explicit_values_win_and_input_is_not_mutated() -> None:
    raw: dict[str, Any] = {
        "instance": {"profile": "lab"},
        "approval": {"allow_self_approval": True},
    }
    out = apply_profile_defaults(raw)
    assert out["approval"]["allow_self_approval"] is True  # 明示値が優先
    assert out["history"]["isolation"] == "user_thread"
    assert "history" not in raw  # 元は変更しない


def test_invalid_profile_adds_nothing() -> None:
    raw: dict[str, Any] = {"instance": {"profile": "nope"}}
    assert apply_profile_defaults(raw) == raw
    assert apply_profile_defaults({}) == {}
