"""ue_mandatory_belt: the mandatory predicate, the missing-declaration check and the run-block readiness."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_belts as rb
from coordinator_core.ops.dispatch_emit import ue_mandatory_belt as umb


class _Defs:
    def get(self, _agent_type: str):
        return None


def _plugin(base: Path, name: str, *, pre: bool = True, end: bool = True, hook: bool = False, agents: bool = True) -> Path:
    root = base / name
    (root / "agents").mkdir(parents=True)
    trig = [{"kind": "ue-territory"}]
    if pre:
        (root / "pre-planning-stage.json").write_text(json.dumps({
            "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{name}:scout",
            "min_sizing": "XS", "write_triggers": trig}))
    if end:
        (root / "end-of-run-research-check.json").write_text(json.dumps({
            "schema": "plugin-end-of-run-research-check", "schema_version": 1, "selects": f"{name}:checker",
            "min_sizing": "XS", "aligns_against": "research-found-material", "write_triggers": trig}))
    if agents:
        for agent in ("scout", "checker"):
            (root / "agents" / f"{agent}.md").write_text("---\nname: x\nmodel: sonnet\n---\nb\n")
    if hook:
        (root / "hooks" / "scripts").mkdir(parents=True)
        (root / _GUARD_PATH).write_text("")
        _write_stop_hook(root, [{"matcher": "", "hooks": [_SOUND_HANDLER]}])
    return root


_GUARD_PATH = "hooks/scripts/ue_research_first_stop_guard.py"
_GUARD_ARG = "${CLAUDE_PLUGIN_ROOT}/" + _GUARD_PATH
_SOUND_HANDLER = {"type": "command", "command": "python3", "args": [_GUARD_ARG], "timeout": 10}


def _write_stop_hook(root: Path, groups) -> None:
    (root / "hooks").mkdir(exist_ok=True)
    (root / "hooks" / "hooks.json").write_text(json.dumps({"hooks": {"SubagentStop": groups}}))


def _ue_repo(base: Path, name: str) -> Path:
    repo = base / name
    repo.mkdir()
    (repo / "Game.uproject").write_text("{}")
    return repo


@pytest.mark.parametrize("tshirt,expect", [
    ("M", True), ("m ", True), ("L", True), ("XXL", True), (None, True), ("", True), ("weird", True),
    ("XS", False), ("S", False), (" s", False),
])
def test_mandatory_slots_floor_in_a_ue_repo(monkeypatch: pytest.MonkeyPatch, tshirt, expect) -> None:
    monkeypatch.setattr(umb, "is_ue_repo", lambda _r: True)
    assert umb.mandatory_slots("r", tshirt) == ((rb.SLOT_PRE_PLANNING, rb.SLOT_END_OF_RUN) if expect else ())


def test_a_non_ue_diff_in_a_ue_repo_owes_no_end_of_run_slot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(umb, "is_ue_repo", lambda _r: True)
    pre, end = rb.SLOT_PRE_PLANNING, rb.SLOT_END_OF_RUN
    assert umb.mandatory_slots(tmp_path, "M", ["scripts/lib/install.py"]) == (pre,)
    assert umb.mandatory_slots(tmp_path, "M", ["Source/Game/Foo.cpp"]) == (pre, end)
    assert umb.mandatory_slots(tmp_path, "M", ["scripts/lib/a.py", "Plugins/X/y.txt"]) == (pre, end)
    assert umb.mandatory_slots(tmp_path, "M", []) == (pre, end)
    assert umb.mandatory_slots(tmp_path, "M") == (pre, end)
    assert umb.mandatory_slots(tmp_path, "S", ["scripts/lib/install.py"]) == ()


def test_a_non_ue_repo_has_no_mandatory_slot_at_any_size(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(umb, "is_ue_repo", lambda _r: False)
    assert all(umb.mandatory_slots("r", t) == () for t in ("M", "XXL", None))


def test_missing_mandatory_names_each_slot_without_a_provider() -> None:
    both = (rb.SLOT_PRE_PLANNING, rb.SLOT_END_OF_RUN)
    assert umb.missing_mandatory(both, {rb.SLOT_PRE_PLANNING: [{"plugin": "p"}]}) == [(rb.SLOT_END_OF_RUN, "declaration_missing")]
    assert umb.missing_mandatory(both, {}) == [(s, "declaration_missing") for s in both]
    assert umb.missing_mandatory((), {}) == []


def test_readiness_needs_both_providers_and_a_subagent_stop_hook_in_the_same_package(tmp_path: Path) -> None:
    repo = _ue_repo(tmp_path, "player-preview")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    game = _plugin(pkg, "game-dev")
    assert umb.readiness(repo, roots=[game], defs=_Defs()) == ["SubagentStop guard"]
    sibling = _plugin(pkg, "example-game-repo", pre=False, end=False, hook=True)
    assert umb.readiness(repo, roots=[game, sibling], defs=_Defs()) == []
    (tmp_path / "pkg2").mkdir()
    own = _plugin(tmp_path / "pkg2", "game-dev", hook=True)
    assert umb.readiness(repo, roots=[own], defs=_Defs()) == []


@pytest.mark.parametrize("groups,script_exists", [
    ([{"matcher": "", "hooks": []}], True),
    ([{"matcher": ""}], True),
    ([{"matcher": "", "hooks": [{"type": "command", "command": "", "args": [_GUARD_ARG]}]}], True),
    ([{"matcher": "", "hooks": [{"type": "command", "args": [_GUARD_ARG]}]}], True),
    ([{"matcher": "", "hooks": [_SOUND_HANDLER]}], False),
    ([{"matcher": "", "hooks": [{"type": "command", "command": f"python3 {_GUARD_ARG}"}]}], False),
    ([{"matcher": "", "hooks": [{"type": "command", "command": "true"}]}], True),
    ([{"matcher": "", "hooks": [{**_SOUND_HANDLER, "command": "echo"}]}], True),
    ([{"matcher": "", "hooks": [{**_SOUND_HANDLER, "args": ["${CLAUDE_PLUGIN_ROOT}/hooks/scripts/unrelated.py"]}]}], True),
    ([{"matcher": "", "hooks": [{"type": "command", "command": "python3 ${CLAUDE_PLUGIN_ROOT}/../outside.py"}]}], True),
    ([{"matcher": "", "hooks": [{"command": "python3", "args": ["${CLAUDE_PLUGIN_ROOT}/invalid\0.py"]}]}], True),
    ("not-a-list", True),
])
def test_a_hollow_or_dangling_subagent_stop_entry_leaves_the_guard_missing(
    tmp_path: Path, groups, script_exists: bool,
) -> None:
    repo = _ue_repo(tmp_path, "player-preview")
    game = _plugin(tmp_path, "game-dev", hook=True)
    if not script_exists:
        (game / _GUARD_PATH).unlink()
    (game / "hooks" / "scripts" / "unrelated.py").write_text("")
    (tmp_path / "outside.py").write_text("")
    _write_stop_hook(game, groups)
    assert umb.readiness(repo, roots=[game], defs=_Defs()) == ["SubagentStop guard"]


@pytest.mark.parametrize("command,args", [
    ("python3", [_GUARD_ARG]),
    (f'python3 "{_GUARD_ARG}"', []),
])
def test_readiness_checks_the_complete_script_path(tmp_path: Path, command, args) -> None:
    repo = _ue_repo(tmp_path, "player-preview")
    package = tmp_path / "package with spaces"
    package.mkdir()
    game = _plugin(package, "game-dev", hook=True)
    script = game / _GUARD_PATH
    _write_stop_hook(game, [{"matcher": "", "hooks": [{"type": "command", "command": command, "args": args}]}])
    assert umb.readiness(repo, roots=[game], defs=_Defs()) == []
    script.unlink()
    assert umb.readiness(repo, roots=[game], defs=_Defs()) == ["SubagentStop guard"]


def test_one_sound_handler_among_hollow_ones_lifts_the_guard_part(tmp_path: Path) -> None:
    repo = _ue_repo(tmp_path, "player-preview")
    game = _plugin(tmp_path, "game-dev", hook=True)
    _write_stop_hook(game, [{"matcher": "", "hooks": []}, {"matcher": "", "hooks": [{"command": ""}, _SOUND_HANDLER]}])
    assert umb.readiness(repo, roots=[game], defs=_Defs()) == []


def test_an_unrelated_vendors_hook_does_not_count(tmp_path: Path) -> None:
    repo = _ue_repo(tmp_path, "player-preview")
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    game = _plugin(tmp_path / "a", "game-dev")
    other = _plugin(tmp_path / "b", "other-vendor", pre=False, end=False, hook=True)
    assert umb.readiness(repo, roots=[game, other], defs=_Defs()) == ["SubagentStop guard"]


def test_readiness_names_a_missing_pre_planner_and_aligner(tmp_path: Path) -> None:
    repo = _ue_repo(tmp_path, "player-preview")
    assert umb.readiness(repo, roots=[], defs=_Defs()) == ["pre-planner", "aligner", "SubagentStop guard"]
    gone = _plugin(tmp_path, "game-dev", agents=False, hook=True)
    assert umb.readiness(repo, roots=[gone], defs=_Defs()) == ["pre-planner", "aligner", "SubagentStop guard"]


def _declared_repo(base: Path, name: str, front: str) -> Path:
    repo = base / name
    repo.mkdir()
    (repo / "coordinator.local.md").write_text(f"---\n{front}\n---\n")
    return repo


def test_a_declared_ue_repo_under_any_folder_name_is_blocked_until_ready(tmp_path: Path) -> None:
    repo = _declared_repo(tmp_path, "some-arbitrary-folder", "project_type: unreal-engine")
    msg = umb.run_block_refusal(repo, roots=[], defs=_Defs())
    assert msg is not None and "some-arbitrary-folder" in msg
    assert "pre-planner" in msg and "aligner" in msg and "SubagentStop" in msg


def test_a_non_ue_repo_under_a_formerly_listed_name_is_not_blocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a, **_k):
        raise AssertionError("readiness read for a non-UE repo")

    monkeypatch.setattr(umb, "readiness", boom)
    for name in ("player-preview", "fifa-code-git", "claude-unreal-holodeck"):
        repo = _declared_repo(tmp_path, name, "project_type: web-app")
        assert umb.run_block_refusal(repo, roots=[], defs=_Defs()) is None
    assert umb.run_block_refusal(tmp_path / "agent-klabauter") is None


def test_an_undeclared_repo_with_a_root_uproject_is_blocked(tmp_path: Path) -> None:
    repo = _ue_repo(tmp_path, "some-other-folder")
    msg = umb.run_block_refusal(repo, roots=[], defs=_Defs())
    assert msg is not None and "some-other-folder" in msg and "pre-planner" in msg


def test_run_block_lifts_when_ready(tmp_path: Path) -> None:
    repo = _ue_repo(tmp_path, "fifa-code-git")
    game = _plugin(tmp_path, "game-dev", hook=True)
    assert umb.run_block_refusal(repo, roots=[game], defs=_Defs()) is None
