"""walk_leg.repo_setting: declared walk setting, no defaults."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.walk_leg import repo_setting
from coordinator_core.walk_leg.contract import WalkSettingMissing
from coordinator_core.walk_leg.repo_setting import load_walk_setting

FULL = {
    "debug_login": ["tool", "login", "--as", "{role}"],
    "dev_server": ["tool", "serve"],
    "base_url": "http://localhost:3000",
    "spec_runner": ["tool", "run", "{spec}"],
}


def _declare(root: Path, data) -> None:
    d = root / ".coordinator"
    d.mkdir(parents=True, exist_ok=True)
    (d / "walk-leg.json").write_text(data if isinstance(data, str) else json.dumps(data))


def test_loads_full_setting_and_substitutes_placeholders(tmp_path):
    _declare(tmp_path, FULL)
    s = load_walk_setting(tmp_path)
    assert s.base_url == "http://localhost:3000"
    assert s.dev_server == ("tool", "serve")
    assert s.debug_login_argv("admin") == ["tool", "login", "--as", "admin"]
    assert s.spec_runner_argv("a.spec.ts") == ["tool", "run", "a.spec.ts"]


def test_missing_file_raises_debug_login(tmp_path):
    with pytest.raises(WalkSettingMissing) as ei:
        load_walk_setting(tmp_path)
    assert ei.value.key == "debug_login"


@pytest.mark.parametrize("key", list(FULL))
def test_each_missing_key_names_itself(tmp_path, key):
    data = {k: v for k, v in FULL.items() if k != key}
    _declare(tmp_path, data)
    with pytest.raises(WalkSettingMissing) as ei:
        load_walk_setting(tmp_path)
    assert ei.value.key == key


@pytest.mark.parametrize("bad", [{"debug_login": []}, {"debug_login": "tool login"}, {"debug_login": [1]}])
def test_malformed_argv_is_missing(tmp_path, bad):
    _declare(tmp_path, {**FULL, **bad})
    with pytest.raises(WalkSettingMissing) as ei:
        load_walk_setting(tmp_path)
    assert ei.value.key == "debug_login"


def test_unparseable_or_non_object_file_is_missing(tmp_path):
    _declare(tmp_path, "{not json")
    with pytest.raises(WalkSettingMissing):
        load_walk_setting(tmp_path)
    _declare(tmp_path, "[]")
    with pytest.raises(WalkSettingMissing):
        load_walk_setting(tmp_path)


def test_module_hardcodes_no_tool_command():
    src = Path(repo_setting.__file__).read_text(encoding="utf-8")
    for word in ("pnpm", "npx", "playwright"):
        assert word not in src
