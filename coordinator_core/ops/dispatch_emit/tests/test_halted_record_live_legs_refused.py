"""A halt record is refused while the run's workflow has started-but-unreturned legs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run, terminal_commit
from coordinator_core.ops.dispatch_emit.ask_contract import HALTED_RECORD_PARAM, RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_halt_names_held_rows import RUN, _git, repo  # noqa: F401

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

SID = "11111111-2222-3333-4444-555555555555"
HALT = {"halted": "stop_rule", "reason": "replay"}


def _event(kind: str, agent: str) -> str:
    return json.dumps({"type": kind, "agentId": agent})


def _journal(tmp_path: Path, monkeypatch, events: list, metas: dict) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    wf = tmp_path / "cfg" / "projects" / "slug" / SID / "subagents" / "workflows" / "wf_1"
    wf.mkdir(parents=True)
    (wf / "journal.jsonl").write_text("\n".join(events) + "\n", encoding="utf-8")
    for agent, desc in metas.items():
        (wf / f"agent-{agent}.meta.json").write_text(json.dumps({"description": desc}), encoding="utf-8")
    (wf / "agent-h1.jsonl").write_text(f"scratch/warp/{RUN}/terminal-commit-params.json", encoding="utf-8")


def _halt(root: Path, **extra) -> dict:
    params = {"run_id": RUN, "session_id": SID, HALTED_RECORD_PARAM: HALT, **extra}
    return terminal_commit._handler(params, repo_root=root / ".git")


def _marker_path(root: Path) -> Path:
    return root / RECORD_DIR_ROOT / RUN / halted_run.HALTED_FILE


def test_a_started_unreturned_leg_refuses_and_writes_no_marker(repo, tmp_path, monkeypatch):
    _journal(
        tmp_path, monkeypatch,
        [_event("started", "a1"), _event("started", "h1")],
        {"a1": "executor", "h1": "halt-commit"},
    )

    out = _halt(repo)

    assert out["refused"] == "halt-while-legs-live", out
    assert out["live_legs"] == ["a1"]
    assert "a1" in out["error"]
    assert not _marker_path(repo).exists()


def test_only_the_halt_commit_leg_unsettled_writes_the_marker(repo, tmp_path, monkeypatch):
    _journal(tmp_path, monkeypatch, [_event("started", "h1")], {"h1": "halt-commit"})

    out = _halt(repo)

    assert out["committed"] is True, out
    marker = json.loads(_marker_path(repo).read_text(encoding="utf-8"))
    assert "live_leg_probe" not in marker


def test_an_unlocatable_journal_halts_and_marks_the_probe_unlocated(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "empty-cfg"))

    out = _halt(repo)

    assert out["committed"] is True, out
    assert json.loads(_marker_path(repo).read_text(encoding="utf-8"))["live_leg_probe"] == "unlocated"
