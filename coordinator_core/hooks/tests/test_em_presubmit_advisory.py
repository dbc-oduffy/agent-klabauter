"""hooks.em_presubmit_advisory writes what the plugin's em-presubmit-advisory.py writes; no output."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.hooks import em_presubmit_advisory as op
from coordinator_core.hooks import event_dispatch

_SID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    sdir = _sdir(tmp_path)
    sdir.mkdir(parents=True)
    (sdir / "em-turn-state.json").write_text(
        json.dumps({"turn_id": "t1", "task": True, "submitted": False}), encoding="utf-8"
    )
    return tmp_path


def _sdir(repo: Path) -> Path:
    return repo / ".coordinator-local" / "coordinator-sessions" / _SID


def _fire(repo: Path, tool: str, tool_input: "dict | None" = None, **extra: object) -> dict:
    env = {"COORDINATOR_EM_PROBE_HUBS_DIR": str(repo / "hubs")}
    payload = {
        "session_id": _SID, "cwd": str(repo), "tool_name": tool,
        "tool_input": tool_input or {}, "env": env, **extra,
    }
    return op._handler({"payload": payload})


def _probes(repo: Path) -> list:
    path = _sdir(repo) / "em-presubmit-probes.jsonl"
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_dispatch_event_counts_a_write_in_an_open_task_turn(repo: Path) -> None:
    event_dispatch.dispatch_event(
        {
            "hook_event_name": "PreToolUse",
            "session_id": _SID,
            "cwd": str(repo),
            "tool_name": "Write",
            "tool_input": {"file_path": str(repo / "note.txt"), "content": "x"},
            "env": {"COORDINATOR_EM_PROBE_HUBS_DIR": str(repo / "hubs")},
        }
    )
    assert [row["tool"] for row in _probes(repo)] == ["Write"]


@pytest.mark.parametrize(
    "tool", ["Read", "Grep", "Glob", "Bash", "PowerShell", "Write", "Edit", "MultiEdit", "NotebookEdit"]
)
def test_probe_in_an_open_task_turn_is_counted_silently(repo: Path, tool: str) -> None:
    assert _fire(repo, tool) == {}
    (row,) = _probes(repo)
    assert list(row) == ["ts", "turn_id", "tool"]
    assert (row["turn_id"], row["tool"]) == ("t1", tool)
    assert (repo / "hubs" / _SID).read_text(encoding="utf-8") == str(_sdir(repo).parent)


@pytest.mark.parametrize(
    "tool,tool_input",
    [
        ("Workflow", {"name": "coordinator:engine-ask"}),
        ("Workflow", {"name": "bug-blitz"}),
        ("Bash", {"command": "coordinator-invoke engine_ask.submit '{}'"}),
        ("PowerShell", {"command": "coordinator-invoke workflow.fire '{}'"}),
    ],
)
def test_submission_marks_the_turn_and_stops_counting(repo: Path, tool: str, tool_input: dict) -> None:
    assert _fire(repo, tool, tool_input) == {}
    assert (_sdir(repo) / "em-turn-submitted-t1").exists()
    state = json.loads((_sdir(repo) / "em-turn-state.json").read_text(encoding="utf-8"))
    assert state["submitted"] is True
    _fire(repo, "Read")
    assert _probes(repo) == []


def test_other_workflow_is_neither_probe_nor_submission(repo: Path) -> None:
    _fire(repo, "Workflow", {"name": "research"})
    assert _probes(repo) == []
    assert not (_sdir(repo) / "em-turn-submitted-t1").exists()


@pytest.mark.parametrize(
    "extra",
    [{"agent_id": "a1"}, {"env": {"COORDINATOR_AGENT_ROLE": "worker"}}, {"session_id": "../x"}],
)
def test_non_em_payloads_are_not_counted(repo: Path, extra: dict) -> None:
    assert _fire(repo, "Read", **extra) == {}
    assert _probes(repo) == []


@pytest.mark.parametrize("payload", [{"prompt": "hi"}, "junk", {"payload": []}, {"tool_name": "Read", "cwd": 3}])
def test_unrelated_or_malformed_payload_is_silent(payload: object) -> None:
    assert op._handler(payload) == {}


def test_session_facts_come_from_payload_env_not_os_environ(
    repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COORDINATOR_AGENT_ROLE", "worker")
    monkeypatch.setenv("COORDINATOR_AGENT_WORKER", "1")
    _fire(repo, "Read")
    assert len(_probes(repo)) == 1
