"""The SessionStart dispatcher names every unresolved paused run on every source, and nothing once resumed."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from coordinator_core.hooks import sessionstart_dispatch as sd
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.warm import paused_runs as warm_paused

RUN = "run-aaa111"
SIZING = "state/sizings/s.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    for _k, _s, fn_name in sd._LEGS:
        monkeypatch.setattr(sd, fn_name, lambda payload: None)
    return tmp_path


def _halt(repo: Path, run_id: str = RUN) -> Path:
    rd = repo / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True)
    halted_run.mark_halted(rd, SIZING, {"status": "halted", "halted": "review_blocked", "sizing_rel": SIZING})
    return rd


def _run(repo: Path, source: str) -> str:
    result = asyncio.run(sd._handler({"payload": {"source": source, "cwd": str(repo)}}))
    return result.get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact"])
def test_halted_run_is_surfaced_with_its_resume_command_on_every_source(repo, source) -> None:
    _halt(repo)
    ctx = _run(repo, source)
    assert "PAUSED RUNS: 1 open" in ctx
    assert halt_pauses.PAUSED_RUNS_OP in ctx
    assert RUN not in ctx and halt_pauses.resume_command_for(RUN) not in ctx
    assert len(ctx.removeprefix("[coordinator] ").encode("utf-8")) <= 300


def test_nothing_surfaced_when_no_pause_is_open(repo) -> None:
    assert _run(repo, "compact") == ""


def test_resumed_run_drops_out(repo) -> None:
    rd = _halt(repo)
    assert "PAUSED RUNS" in _run(repo, "compact")
    assert halted_run.mark_resumed(rd)
    assert _run(repo, "compact") == ""


def test_publish_swap_pause_is_surfaced_in_the_same_block(repo) -> None:
    warm_paused.write_paused(repo, run_id="wf-swap1", script_path="/x/s.mjs", args={})
    ctx = _run(repo, "startup")
    assert "PAUSED RUNS: 1 open" in ctx
    assert "wf-swap1" not in ctx
    warm_paused.mark_resumed(repo, "wf-swap1")
    assert _run(repo, "startup") == ""


def test_unreadable_marker_still_surfaces(repo) -> None:
    rd = _halt(repo)
    (rd / halted_run.HALTED_FILE).write_text("{not json", encoding="utf-8")
    assert "PAUSED RUNS: 1 open" in _run(repo, "resume")


def test_failing_pause_read_does_not_break_the_other_legs(repo, monkeypatch) -> None:
    def boom(_root):
        raise RuntimeError("x")

    monkeypatch.setattr(halt_pauses, "open_pauses", boom)
    out = _run(repo, "startup")
    assert "PAUSED RUNS: 0 open; listing failed for a source" in out
    json.dumps(out)


def test_failing_publish_swap_read_names_the_failure(repo, monkeypatch) -> None:
    def boom(_root):
        raise OSError("swap store gone")

    monkeypatch.setattr(warm_paused, "list_pending", boom)
    out = sd.paused_runs_block(repo)
    assert out is not None
    assert "PAUSED RUNS: listing failed (publish-swap pauses: OSError: swap store gone)" in out
    assert "\n" not in out.split("PAUSED RUNS: listing failed", 1)[1].split(")", 1)[0]
