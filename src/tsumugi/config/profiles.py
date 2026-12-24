"""profile(personal / research / lab)が決める既定値(docs/DESIGN.md 3.3 節)。

`profile` が切り替えるのは次の 5 項目の既定値だけで、個別に上書きできる。
ツールの承認レベルには影響しない(全インスタンス共通)。
"""

from __future__ import annotations

import copy
from typing import Any, Literal

Profile = Literal["personal", "research", "lab"]

# (セクション, キー) -> profile ごとの既定値
_PROFILE_DEFAULTS: dict[str, dict[tuple[str, str], Any]] = {
    "personal": {
        ("approval", "allow_self_approval"): True,
        ("history", "isolation"): "user",
        ("llm", "cloud_requires_admin_approval"): False,
        ("llm", "allow_cloud_fallback"): True,
        ("bodylog", "notify_members"): False,
    },
    "research": {
        ("approval", "allow_self_approval"): True,
        ("history", "isolation"): "user",
        ("llm", "cloud_requires_admin_approval"): False,
        ("llm", "allow_cloud_fallback"): True,
        ("bodylog", "notify_members"): False,
    },
    "lab": {
        ("approval", "allow_self_approval"): False,
        ("history", "isolation"): "user_thread",
        ("llm", "cloud_requires_admin_approval"): True,
        ("llm", "allow_cloud_fallback"): False,
        ("bodylog", "notify_members"): True,
    },
}


def profile_defaults(profile: str) -> dict[tuple[str, str], Any]:
    """profile の既定値を返す。未知の profile は KeyError。"""
    return dict(_PROFILE_DEFAULTS[profile])


def apply_profile_defaults(raw: dict[str, Any]) -> dict[str, Any]:
    """設定の辞書に、profile の既定値を補う(明示された値は上書きしない)。

    `instance.profile` が不正な場合は何も補わない(後続の検証がエラーにする)。
    """
    result = copy.deepcopy(raw)
    instance = result.get("instance")
    profile = instance.get("profile") if isinstance(instance, dict) else None
    if not isinstance(profile, str) or profile not in _PROFILE_DEFAULTS:
        return result
    for (section, key), value in _PROFILE_DEFAULTS[profile].items():
        sec = result.get(section)
        if sec is None:
            sec = result[section] = {}
        if isinstance(sec, dict):
            sec.setdefault(key, value)
    return result
