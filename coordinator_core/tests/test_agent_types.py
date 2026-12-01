"""Tests for coordinator_core.agent_types: transcript proof of loaded types and the substitute chains."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core import agent_types as at

SID = "11111111-2222-3333-4444-555555555555"
LEAN = ["lean-editor", "lean-reader", "lean-shell", "lean-web"]


def _delta(added=(), removed=(), initial=False, sidechain=False) -> str:
    return json.dumps(
        {
            "isSidechain": sidechain,
            "attachment": {
                "type": "agent_listing_delta",
                "addedTypes": list(added),
                "removedTypes": list(removed),
                "isInitial": initial,
            },
        },
        separators=(",", ":"),
    )


def _transcript(tmp_path: Path, lines) -> Path:
    projects = tmp_path / "projects"
    (projects / "proj").mkdir(parents=True)
    (projects / "proj" / f"{SID}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return projects


@pytest.fixture
def plugin_root(tmp_path: Path) -> str:
    agents = tmp_path / "plugin" / "agents"
    agents.mkdir(parents=True)
    for stem in LEAN:
        tools = '["Read", "WebSearch"]' if stem == "lean-web" else '["Read", "Grep"]'
        (agents / f"{stem}.md").write_text(f"---\nname: {stem}\ntools: {tools}\n---\n\nbody\n")
    return str(tmp_path / "plugin")


def test_initial_listing_gives_types(tmp_path):
    projects = _transcript(tmp_path, [_delta(["a", "coordinator:executor"], initial=True)])
    assert at.loaded_agent_types(SID, projects_root=projects) == {"a", "coordinator:executor"}


def test_removed_types_delta_removes_the_type(tmp_path):
    projects = _transcript(
        tmp_path,
        [_delta(["a", "b"], initial=True), _delta(removed=["b"]), _delta(added=["c"])],
    )
    assert at.loaded_agent_types(SID, projects_root=projects) == {"a", "c"}


def test_newest_initial_listing_discards_earlier_state(tmp_path):
    projects = _transcript(tmp_path, [_delta(["old"], initial=True), _delta(["new"], initial=True)])
    assert at.loaded_agent_types(SID, projects_root=projects) == {"new"}


def test_sidechain_delta_is_skipped(tmp_path):
    projects = _transcript(
        tmp_path, [_delta(["a"], initial=True), _delta(["x"], sidechain=True)]
    )
    assert at.loaded_agent_types(SID, projects_root=projects) == {"a"}


def test_quoted_marker_text_is_not_believed(tmp_path):
    quoted = json.dumps({"type": "user", "content": '"attachment":{"type":"agent_listing_delta" fake'})
    forged = '{"attachment":{"type":"agent_listing_delta","addedTypes":["zzz"],"isInitial":true} not json'
    projects = _transcript(tmp_path, [_delta(["a"], initial=True), quoted, forged])
    assert at.loaded_agent_types(SID, projects_root=projects) == {"a"}


def test_a_grown_transcript_replaces_its_memo_entry_instead_of_accumulating(tmp_path):
    at._transcript_memo.clear()
    projects = _transcript(tmp_path, [_delta(["a"], initial=True)])
    assert at.loaded_agent_types(SID, projects_root=projects) == {"a"}
    path = projects / "proj" / f"{SID}.jsonl"
    path.write_text(path.read_text(encoding="utf-8") + _delta(added=["b"]) + "\n", encoding="utf-8")
    assert at.loaded_agent_types(SID, projects_root=projects) == {"a", "b"}
    assert len([k for k in at._transcript_memo if k[0] == str(path)]) == 1


def test_no_transcript_or_no_listing_is_none(tmp_path):
    assert at.loaded_agent_types(SID, projects_root=tmp_path / "none") is None
    projects = _transcript(tmp_path, [json.dumps({"type": "user"})])
    assert at.loaded_agent_types(SID, projects_root=projects) is None


def test_lean_available_only_when_all_loaded(tmp_path, plugin_root):
    full = _transcript(tmp_path, [_delta([f"coordinator:{s}" for s in LEAN], initial=True)])
    assert at.lean_agents_available(SID, plugin_root=plugin_root, projects_root=full) is True


def test_lean_files_on_disk_only_is_false(tmp_path, plugin_root):
    projects = _transcript(tmp_path, [_delta(["coordinator:executor"], initial=True)])
    assert at.lean_agents_available(SID, plugin_root=plugin_root, projects_root=projects) is False


def test_lean_partial_listing_is_false(tmp_path, plugin_root):
    projects = _transcript(tmp_path, [_delta([f"coordinator:{s}" for s in LEAN[:-1]], initial=True)])
    assert at.lean_agents_available(SID, plugin_root=plugin_root, projects_root=projects) is False


def test_lean_removed_after_listing_is_false(tmp_path, plugin_root):
    projects = _transcript(
        tmp_path,
        [_delta([f"coordinator:{s}" for s in LEAN], initial=True), _delta(removed=["coordinator:lean-web"])],
    )
    assert at.lean_agents_available(SID, plugin_root=plugin_root, projects_root=projects) is False


def test_lean_no_transcript_or_no_lean_files_is_false(tmp_path, plugin_root):
    assert at.lean_agents_available(SID, plugin_root=plugin_root, projects_root=tmp_path / "none") is False
    empty = tmp_path / "empty"
    (empty / "agents").mkdir(parents=True)
    projects = _transcript(tmp_path, [_delta(["coordinator:executor"], initial=True)])
    assert at.lean_agents_available(SID, plugin_root=str(empty), projects_root=projects) is False


_ALL = frozenset(
    f"coordinator:{n}"
    for n in (
        "executor", "enricher", "spike-worker", "code-reviewer", "plan-reviewer", "git-commit-agent",
        "op-relay", "queue-grind-op-runner", "exit-criterion-judge", "research-worker",
    )
) | {f"coordinator:{s}" for s in LEAN}


def _sub(agent_type, loaded, on_disk=_ALL, plugin_root=None):
    return at.substitute_agent_type(agent_type, on_disk=on_disk, loaded=loaded, plugin_root=plugin_root)


def test_usable_type_returns_itself():
    assert _sub("coordinator:lean-reader", _ALL) == "coordinator:lean-reader"
    assert _sub("coordinator:research-worker", None) == "coordinator:research-worker"


def test_lean_unloaded_goes_to_executor(plugin_root):
    loaded = _ALL - {"coordinator:lean-reader"}
    assert _sub("coordinator:lean-reader", loaded, plugin_root=plugin_root) == "coordinator:executor"


def test_lean_with_web_search_goes_to_spike_worker(plugin_root):
    loaded = _ALL - {"coordinator:lean-web"}
    assert _sub("coordinator:lean-web", loaded, plugin_root=plugin_root) == "coordinator:spike-worker"
    loaded = loaded - {"coordinator:spike-worker"}
    assert _sub("coordinator:lean-web", loaded, plugin_root=plugin_root) == "coordinator:executor"


def test_lean_with_unknown_loaded_is_unusable_even_on_disk(plugin_root):
    assert _sub("coordinator:lean-shell", None, plugin_root=plugin_root) == "coordinator:executor"


def test_relay_pair_substitute_each_other_then_executor():
    loaded = _ALL - {"coordinator:op-relay"}
    assert _sub("coordinator:op-relay", loaded) == "coordinator:queue-grind-op-runner"
    loaded = loaded - {"coordinator:queue-grind-op-runner"}
    assert _sub("coordinator:op-relay", loaded) == "coordinator:executor"


def test_reviewer_and_judge_roles_go_to_code_reviewer_then_executor():
    loaded = _ALL - {"coordinator:plan-reviewer", "coordinator:exit-criterion-judge"}
    assert _sub("coordinator:plan-reviewer", loaded) == "coordinator:code-reviewer"
    assert _sub("coordinator:exit-criterion-judge", loaded) == "coordinator:code-reviewer"
    loaded = loaded - {"coordinator:code-reviewer"}
    assert _sub("coordinator:plan-reviewer", loaded) == "coordinator:executor"


def test_other_coordinator_type_goes_to_executor():
    assert _sub("coordinator:research-worker", _ALL - {"coordinator:research-worker"}) == "coordinator:executor"


def test_executor_and_commit_agent_have_no_substitute():
    assert _sub("coordinator:executor", _ALL - {"coordinator:executor"}) is None
    assert _sub("coordinator:git-commit-agent", _ALL - {"coordinator:git-commit-agent"}) is None


def test_exhausted_chain_is_none_never_a_forbidden_type():
    loaded = frozenset({"coordinator:enricher", "general-purpose", "claude"})
    for name in ("coordinator:lean-reader", "coordinator:op-relay", "coordinator:plan-reviewer", "coordinator:research-worker"):
        assert _sub(name, loaded) is None


def test_no_chain_returns_enricher_general_purpose_or_claude(plugin_root):
    everything = _ALL | {"general-purpose", "claude", "Explore"}
    for name in sorted(_ALL - {"coordinator:enricher"}):
        for loaded in (everything, None, frozenset({"coordinator:enricher", "general-purpose", "claude"})):
            result = _sub(name, loaded, on_disk=everything, plugin_root=plugin_root)
            assert result not in {"coordinator:enricher", "general-purpose", "claude"}


def test_forbidden_type_named_directly_is_not_returned():
    assert _sub("general-purpose", frozenset({"general-purpose"})) is None
    assert _sub("claude", None) is None
