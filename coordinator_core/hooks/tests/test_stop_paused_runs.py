"""The Stop fan-in advises on every unresolved paused run each Stop, never denies, and skips subagent stops."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core.hooks import stop_dispatch as st
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT

RUN = "run-bbb222"
SIZING = "state/sizings/s.yaml"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    return tmp_path


def _halt(repo: Path) -> Path:
    rd = repo / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True)
    halted_run.mark_halted(rd, SIZING, {"status": "halted", "halted": "criterion_not_met", "sizing_rel": SIZING})
    return rd


def _leg(repo: Path, **extra):
    return st._paused_runs_stop_handler({"payload": {"cwd": str(repo), "session_id": "s", **extra}})


def test_halted_run_yields_an_advisory_not_a_deny(repo) -> None:
    _halt(repo)
    result = _leg(repo)
    text = result["hookSpecificOutput"]["additionalContext"]
    assert "PAUSED RUNS" in text and "dispatch.paused_runs" in text
    assert halt_pauses.resume_command_for(RUN) not in text and len(text.encode("utf-8")) <= 300
    assert result["hookSpecificOutput"].get("permissionDecision") != "deny"


def test_advisory_repeats_on_every_stop_until_resumed(repo) -> None:
    rd = _halt(repo)
    assert "PAUSED RUNS" in str(_leg(repo))
    assert "PAUSED RUNS" in str(_leg(repo, stop_hook_active=True))
    assert halted_run.mark_resumed(rd)
    assert "PAUSED RUNS" not in str(_leg(repo))


def test_subagent_stop_is_silent(repo) -> None:
    _halt(repo)
    assert "PAUSED RUNS" not in str(_leg(repo, agent_id="a1"))


def test_no_pause_is_silent(repo) -> None:
    assert "PAUSED RUNS" not in str(_leg(repo))


def test_fan_in_carries_the_block_and_stays_an_advisory(repo, monkeypatch) -> None:
    _halt(repo)
    monkeypatch.setattr(st, "_FOLDED_LEGS", tuple(x for x in st._FOLDED_LEGS if x[0] == "paused_runs"))
    result = asyncio.run(st._handler({"payload": {"cwd": str(repo), "session_id": "s", "transcript_path": ""}}))
    assert "PAUSED RUNS" in str(result)
    assert "deny" not in str(result.get("hookSpecificOutput", {}).get("permissionDecision", ""))
