"""Tests for `group_em.teammates` -- the Group-EM's standing-teammate assertion.

Both teammates get a present arm and an absent arm, and the two are asserted
SEPARATELY: a Group-EM missing the fleet watcher is the worse of the two
failures (it makes a stopped fleet look healthy), so a test that only checked
"some teammate is there" would pass on exactly the case that matters most.

The sidecar fixtures below are copied from real `.meta.json` files in this
machine's own projects tree, including the asymmetry that motivates the
two-namespace matcher: the assistant is dispatched by agent TYPE, the fleet
watcher as a NAMED `general-purpose` agent.

Spec backlink: state/sizings/2026-08-31-a-crowned-group-em-always-has-a-warm-assistant.yaml
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from coordinator_core.group_em import teammates


ASSISTANT_META = {
    "agentType": "coordinator:group-em-assistant",
    "description": "Standing GEM assistant",
    "name": "gem-assistant",
    "toolUseId": "toolu_stub_assistant",
    "spawnDepth": 1,
}

WATCH_META = {
    "agentType": "general-purpose",
    "description": "Standing fleet watcher",
    "name": "fleet-watch",
    "toolUseId": "toolu_stub_watch",
    "spawnDepth": 1,
    "model": "haiku",
}

UNRELATED_META = {
    "agentType": "coordinator:staff-eng",
    "description": "the Staff Engineer plan review",
    "toolUseId": "toolu_stub_patrik",
    "spawnDepth": 1,
}

SESSION_ID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def group_em_home(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    repo_root = str(tmp_path / "repo")

    def write_sidecar(stem: str, meta) -> None:
        directory = Path(teammates.subagents_dir(repo_root, SESSION_ID))
        directory.mkdir(parents=True, exist_ok=True)
        if meta is None:
            (directory / f"{stem}.meta.json").write_text("{not json", encoding="utf-8")
        else:
            (directory / f"{stem}.meta.json").write_text(
                json.dumps(meta), encoding="utf-8"
            )
        (directory / f"{stem}.jsonl").write_text("", encoding="utf-8")

    return repo_root, write_sidecar


def test_both_teammates_present_discharges_the_obligation(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa1", ASSISTANT_META)
    write_sidecar("agent-aaaa2", WATCH_META)
    write_sidecar("agent-aaaa3", UNRELATED_META)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["agents"]["group_em_assistant"]["present"] is True
    assert result["agents"]["fleet_watch"]["present"] is True
    assert result["missing"] == []
    assert result["dispatch_required"] is False
    assert result["unreadable"] is False
    assert result["probe"] == "subagent-dispatch-record"


def test_codex_presence_uses_exact_live_child_and_parent_ids(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-stale", ASSISTANT_META)
    parent = {"sessionId": SESSION_ID, "provider": "codex"}
    child = {"provider": "codex", "role": "worker_leg", "parentSessionId": SESSION_ID}
    watcher = {**child, "sessionId": "watch-id", "name": "fleet-watch"}
    wrong_parent = {**child, "sessionId": "wrong-id", "name": "gem-assistant",
                    "parentSessionId": SESSION_ID + "0"}
    wrong_provider = {**child, "sessionId": "claude-id", "name": "gem-assistant",
                      "provider": "claude"}
    self_row = {**parent, "role": "subagent", "parentSessionId": SESSION_ID, "name": "gem-assistant"}
    wrong_role = {**child, "sessionId": "em-id", "name": "gem-assistant", "role": "em"}
    synthetic_worker = {**child, "sessionId": "codex:run-id", "name": "gem-assistant"}

    result = teammates.presence(
        repo_root, SESSION_ID,
        [parent, self_row, watcher, wrong_parent, wrong_provider, wrong_role, synthetic_worker],
    )

    assert result["probe"] == "box-session-inventory"
    assert result["subagents_dir"] is None
    assert result["unreadable"] is False
    assert result["agents"]["fleet_watch"]["dispatch_records"] == ["watch-id"]
    assert result["missing"] == ["group_em_assistant"]

    assistant = {**child, "sessionId": "assistant-id", "name": "gem-assistant", "role": "subagent"}
    result = teammates.presence(repo_root, SESSION_ID, [parent, watcher, assistant])
    assert result["agents"]["group_em_assistant"]["dispatch_records"] == ["assistant-id"]
    assert result["dispatch_required"] is False


@pytest.mark.parametrize(("role", "parent_id"), [("subagent", None), ("worker_leg", "root-id")])
def test_codex_child_cannot_satisfy_root_teammate_obligation(group_em_home, role, parent_id):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-old-watch", WATCH_META)
    caller = {"sessionId": SESSION_ID, "provider": "codex", "role": role,
              "parentSessionId": parent_id}
    watcher = {"sessionId": "nested-watch", "provider": "codex", "role": "subagent",
               "parentSessionId": SESSION_ID, "name": "fleet-watch"}

    result = teammates.presence(repo_root, SESSION_ID, [caller, watcher])

    assert result["probe"] == "box-session-inventory"
    assert result["unreadable"] is True
    assert result["missing"] == ["fleet_watch", "group_em_assistant"]


@pytest.mark.parametrize("box_sessions", [None, []])
def test_known_codex_parent_without_live_row_cannot_use_claude_sidecars(
    group_em_home, monkeypatch, box_sessions,
):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-old-watch", WATCH_META)
    write_sidecar("agent-old-assistant", ASSISTANT_META)
    monkeypatch.setenv("CODEX_THREAD_ID", SESSION_ID)

    result = teammates.presence(repo_root, SESSION_ID, box_sessions)

    assert result["probe"] == "box-session-inventory"
    assert result["unreadable"] is True
    assert result["subagents_dir"] is None
    assert result["missing"] == ["fleet_watch", "group_em_assistant"]


def test_claude_sidecars_still_serve_a_session_with_no_codex_row(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa1", ASSISTANT_META)

    result = teammates.presence(repo_root, SESSION_ID, [{"sessionId": "other", "provider": "codex"}])

    assert result["probe"] == "subagent-dispatch-record"
    assert result["agents"]["group_em_assistant"]["present"] is True


def test_absent_assistant_is_reported_alone(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa2", WATCH_META)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["agents"]["fleet_watch"]["present"] is True
    assert result["agents"]["group_em_assistant"]["present"] is False
    assert result["missing"] == ["group_em_assistant"]
    assert result["dispatch_required"] is True


def test_absent_fleet_watch_is_reported_alone(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa1", ASSISTANT_META)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["agents"]["group_em_assistant"]["present"] is True
    assert result["agents"]["fleet_watch"]["present"] is False
    assert result["missing"] == ["fleet_watch"]
    assert result["dispatch_required"] is True


def test_neither_teammate_reports_the_watcher_first(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa3", UNRELATED_META)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["missing"] == ["fleet_watch", "group_em_assistant"]
    assert result["dispatch_required"] is True
    assert result["unreadable"] is False


def test_unnamed_assistant_matches_on_agent_type(group_em_home):
    repo_root, write_sidecar = group_em_home
    meta = dict(ASSISTANT_META)
    del meta["name"]
    write_sidecar("agent-aaaa1", meta)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["agents"]["group_em_assistant"]["present"] is True


def test_fleet_watch_matches_on_name_despite_generic_agent_type(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa2", WATCH_META)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["agents"]["fleet_watch"]["present"] is True
    assert result["agents"]["fleet_watch"]["dispatch_records"] == ["agent-aaaa2"]


def test_missing_subagents_dir_is_unreadable_not_a_verified_absence(group_em_home):
    repo_root, _write_sidecar = group_em_home

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["unreadable"] is True
    assert result["dispatch_required"] is True
    assert result["missing"] == ["fleet_watch", "group_em_assistant"]


def test_no_session_id_is_unreadable(group_em_home):
    repo_root, _write_sidecar = group_em_home

    result = teammates.presence(repo_root, None)

    assert result["unreadable"] is True
    assert result["subagents_dir"] is None
    assert result["dispatch_required"] is True


def test_malformed_sidecar_never_satisfies_the_obligation(group_em_home):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa1", None)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["missing"] == ["fleet_watch", "group_em_assistant"]


def test_presence_reads_no_clock(group_em_home, monkeypatch):
    repo_root, write_sidecar = group_em_home
    write_sidecar("agent-aaaa1", ASSISTANT_META)
    write_sidecar("agent-aaaa2", WATCH_META)
    directory = Path(teammates.subagents_dir(repo_root, SESSION_ID))
    for child in directory.iterdir():
        os.utime(child, (0, 0))

    def _no_clock(*_args, **_kwargs):  # pragma: no cover - fails the test if hit
        raise AssertionError("teammates.presence must not read a clock")

    monkeypatch.setattr(teammates.os.path, "getmtime", _no_clock)
    monkeypatch.setattr(teammates.os.path, "getctime", _no_clock)

    result = teammates.presence(repo_root, SESSION_ID)

    assert result["dispatch_required"] is False
