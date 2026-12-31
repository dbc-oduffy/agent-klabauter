"""Tool-surface hook gates resolve their deny at the guard-policy point."""

import pytest

from coordinator_core import machine_profile
from coordinator_core.hooks import block_worktree_tool
from pathlib import Path

_GLOBAL = "MACHINE_LOCAL_COORDINATOR_GUARD_LEVEL"
_WORKTREE_KEY = _GLOBAL + "_BLOCK-WORKTREE-TOOL"

_ENTER = {"tool_name": "EnterWorktree"}


@pytest.fixture
def isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    reg = tmp_path / "reg"
    reg.mkdir()
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(reg))
    monkeypatch.delenv(_GLOBAL, raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    machine_profile.reset_cache()
    yield monkeypatch
    machine_profile.reset_cache()


def _denies(result):
    return (result.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


def _flag(mp, key, value) -> None:
    mp.setenv(key, value)
    machine_profile.reset_cache()


def test_no_flags_registered_guard_denies(isolated) -> None:
    out = block_worktree_tool._handler(dict(_ENTER))
    assert _denies(out)
    assert out["hookSpecificOutput"]["permissionDecisionReason"]


def test_global_strict_denies_worktree_entry(isolated) -> None:
    _flag(isolated, _GLOBAL, "strict")
    assert _denies(block_worktree_tool._handler(dict(_ENTER)))


def test_global_warn_does_not_silence_a_registered_deny(isolated) -> None:
    _flag(isolated, _GLOBAL, "warn")
    assert _denies(block_worktree_tool._handler(dict(_ENTER)))


def test_per_guard_off_does_not_silence_a_registered_deny(isolated) -> None:
    _flag(isolated, _WORKTREE_KEY, "off")
    assert _denies(block_worktree_tool._handler(dict(_ENTER)))


@pytest.mark.parametrize(
    "modname",
    [
        "block_worktree_tool",
        "check_claude_md_size",
        "enforce_agent_model_pin",
        "guard_doctrine_changelog_prose",
        "guard_doctrine_surface_ratio",
    ],
)
def test_guard_name_is_kebab_of_module(modname) -> None:
    import importlib

    mod = importlib.import_module("coordinator_core.hooks." + modname)
    assert mod.GUARD_NAME == modname.replace("_", "-")
