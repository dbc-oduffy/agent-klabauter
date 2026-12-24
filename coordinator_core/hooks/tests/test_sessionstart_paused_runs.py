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

RUN = "warp-aaa111"
SIZING = "state/sizings/s.yaml"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    for _k, _s, fn_name in sd._LEGS:
        monkeypatch.setattr(sd, fn_name, lambda payload: None)
    return tmp_path


def _halt(repo: Path, run_id: str = RUN, halted: str = "review_blocked") -> Path:
    rd = repo / RECORD_DIR_ROOT / run_id
    rd.mkdir(parents=True)
    halted_run.mark_halted(rd, SIZING, {"status": "halted", "halted": halted, "sizing_rel": SIZING})
    return rd


def _run(repo: Path, source: str) -> str:
    result = asyncio.run(sd._handler({"payload": {"source": source, "cwd": str(repo)}}))
    return result.get("hookSpecificOutput", {}).get("additionalContext", "")


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact"])
def test_halted_run_is_surfaced_with_its_resume_command_on_every_source(repo, source) -> None:
    _halt(repo)
    ctx = _run(repo, source)
    assert f"PAUSED RUNS: 1 open ({RUN})" in ctx
    assert halt_pauses.PAUSED_RUNS_OP in ctx
    assert "\n" not in ctx.removeprefix("[coordinator] ")
    assert len(ctx.removeprefix("[coordinator] ").encode("utf-8")) <= 300


def _long_id(i: int) -> str:
    return f"warp-2026-12-11-fix-sessionstart-leg-red-tests-cc6882-20261213T10581{i}-f3e85f"


def test_many_halted_runs_cap_the_ids_and_stay_within_the_budget(repo) -> None:
    ids = [_long_id(i) for i in range(5)]
    for run_id in ids:
        _halt(repo, run_id)
    line = _run(repo, "startup").removeprefix("[coordinator] ")
    assert line.startswith("PAUSED RUNS: 5 open (")
    assert len(line.encode("utf-8")) <= 300
    shown = [r for r in ids if r in line]
    assert 1 <= len(shown) <= 3
    assert f"+{5 - len(shown)} more" in line
    assert halt_pauses.PAUSED_RUNS_OP in line


def test_three_short_ids_are_all_named_without_a_more_suffix(repo) -> None:
    ids = ["warp-a", "warp-b", "warp-c"]
    for run_id in ids:
        _halt(repo, run_id)
    line = _run(repo, "startup")
    assert all(r in line for r in ids)
    assert "more" not in line
    _halt(repo, "warp-d")
    line = _run(repo, "startup")
    assert "+1 more" in line and sum(r in line for r in [*ids, "warp-d"]) == 3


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
    assert "PAUSED RUNS: 1 open (wf-swap1)" in ctx
    warm_paused.mark_resumed(repo, "wf-swap1")
    assert _run(repo, "startup") == ""


def test_unreadable_marker_still_surfaces(repo) -> None:
    rd = _halt(repo)
    (rd / halted_run.HALTED_FILE).write_text("{not json", encoding="utf-8")
    assert f"PAUSED RUNS: 1 open ({RUN})" in _run(repo, "resume")


def test_a_run_resume_paused_refuses_is_not_advertised_in_the_block_or_the_listing(repo, monkeypatch) -> None:
    monkeypatch.setattr(halt_pauses, "_sizing_missing", lambda root, sizing_rel: False)
    # usage_limit is the one kind whose advertised route is resume_paused.
    accepted = _halt(repo, halted="usage_limit")
    refused = _halt(repo, "run-notwarp", halted="usage_limit")  # resume_paused refuses a non warp-*/ask-* run id
    assert halt_pauses.resume_gate_refusal(repo, RUN) is None
    reason = halt_pauses.resume_gate_refusal(repo, "run-notwarp")
    assert reason and "is not halted" in reason
    assert halt_pauses.resume_paused({"run_id": "run-notwarp"}, repo)["error"] == reason
    line = _run(repo, "startup")
    assert f"({RUN})" in line and "run-notwarp" not in line
    assert [p.run_id for p in halt_pauses.open_pauses(repo)] == [RUN]
    assert accepted.is_dir() and refused.is_dir()


def test_failing_pause_read_does_not_break_the_other_legs(repo, monkeypatch) -> None:
    def boom(_root):
        raise RuntimeError("x")

    monkeypatch.setattr(halt_pauses, "open_pauses", boom)
    out = _run(repo, "startup")
    assert "PAUSED RUNS: 0 open; listing failed (halted runs: RuntimeError: x)" in out
    json.dumps(out)


def test_failing_publish_swap_read_names_the_failure(repo, monkeypatch) -> None:
    def boom(_root):
        raise OSError("swap store gone")

    monkeypatch.setattr(warm_paused, "list_pending", boom)
    out = sd.paused_runs_block(repo)
    assert out is not None
    assert "PAUSED RUNS: listing failed (publish-swap pauses: OSError: swap store gone)" in out
    assert "\n" not in out.split("PAUSED RUNS: listing failed", 1)[1].split(")", 1)[0]
