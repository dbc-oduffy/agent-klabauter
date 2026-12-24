"""Behavioral tests for the drive-root / home new-top-level Write/Edit guard, driven through ``check()``."""

from __future__ import annotations

import pytest

from coordinator_core.write_guards import block_drive_root_new_dir_write as guard
from coordinator_core.write_guards import block_home_root_write
from pathlib import Path


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    root = tmp_path / "root"
    home = tmp_path / "home"
    root.mkdir()
    home.mkdir()
    (root / "existing").mkdir()
    monkeypatch.setenv("COORDINATOR_DRIVE_ROOTS", str(root))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR", raising=False)
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: home))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path / "registry"))
    return root, home


def _payload(path, tool: str = "Write", key: str = "file_path", **extra):
    """A subagent payload (carries `agent_id`) unless `extra` overrides it."""
    return {"tool_name": tool, "tool_input": {key: str(path)}, "agent_id": "sub-1", **extra}


def _both(payload):
    """`payload` as a subagent and as the main session (no `agent_id`)."""
    return payload, {k: v for k, v in payload.items() if k != "agent_id"}


def _reason(out):
    """The guard is a box-degrading deny (PM R2): a refusal carrying the reason."""
    body = out["hookSpecificOutput"]
    assert body["permissionDecision"] == "deny"
    return body["permissionDecisionReason"]


def test_write_to_new_top_level_is_denied_naming_scratch(world) -> None:
    root, _ = world
    reason = _reason(guard.check(_payload(root / "fresh" / "f.txt")))
    assert "<repo>/scratch/" in reason
    assert "fresh" in reason
    assert "COORDINATOR_" not in reason


@pytest.mark.parametrize("tool,key", [("Edit", "file_path"), ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")])
def test_other_tools_are_judged(world, tool, key) -> None:
    root, _ = world
    assert guard.check(_payload(root / "fresh" / "n.ipynb", tool, key)) is not None


def test_existing_top_level_and_nested_allowed(world) -> None:
    root, _ = world
    for target in (root / "existing" / "f.txt", root / "existing" / "a" / "b" / "f.txt"):
        for payload in _both(_payload(target)):
            assert guard.check(payload) is None


def test_placed_checkout_allowed(world) -> None:
    root, _ = world
    (root / "placed" / ".git").mkdir(parents=True)
    for payload in _both(_payload(root / "placed" / "src" / "f.py")):
        assert guard.check(payload) is None


def test_payload_env_override_allows(world) -> None:
    root, _ = world
    payload = _payload(root / "fresh" / "f.txt", env={"COORDINATOR_ALLOW_DRIVE_ROOT_NEW_DIR": "1"})
    for p in _both(payload):
        assert guard.check(p) is None


def test_main_session_and_subagent_are_both_denied(world) -> None:
    root, home = world
    for target in (root / "fresh" / "f.txt", home / "newdir" / "f.txt"):
        sub, main = _both(_payload(target))
        assert _reason(guard.check(main))
        assert _reason(guard.check({**main, "agent_id": ""}))
        assert _reason(guard.check(sub))


def test_general_work_cwd_is_allowed(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.session import general_work_scope as gws

    root, _ = world
    monkeypatch.setattr(gws, "general_work_root", lambda: str(root / "existing"))
    for payload in _both(_payload(root / "fresh" / "f.txt", cwd=str(root / "existing"))):
        assert guard.check(payload) is None


def test_group_em_cwd_is_denied(world, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.group_em import gem_home

    root, _ = world
    gem = root / "gem-home"
    gem.mkdir()
    monkeypatch.setattr(gem_home, "gem_root", lambda: str(gem))
    for payload in _both(_payload(root / "fresh" / "f.txt", cwd=str(gem))):
        assert _reason(guard.check(payload))


def test_home_new_first_component_denied_but_depth_one_left_to_home_pair(world) -> None:
    _, home = world
    assert guard.check(_payload(home / "newdir" / "f.txt")) is not None
    target = home / "fo.txt"
    assert guard.check(_payload(target)) is None
    assert block_home_root_write.check(_payload(target)) is not None


def test_malformed_payload_allows(world) -> None:
    assert guard.check({"tool_input": "nope"}) is None
    assert guard.check({}) is None
    assert guard.check({"tool_input": {"file_path": ""}}) is None
