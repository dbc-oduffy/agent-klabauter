"""A nested tool-gate ok:false halts the outer fire: typed refusal, nonzero exit, halted marker, no minted marker left."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from coordinator_core.ask_spool import minted_bound, record
from coordinator_core.ops import content_root_resolve as crr
from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir
from coordinator_core.ops.dispatch_emit.returned_halt import land_returned_halt

RUN = "ask-20261208T000000-abcdef"
SIZING = "state/sizings/mine.yaml"
NAME = "resolve-coordinator-clone"


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _minted_run(repo: Path) -> Path:
    run_token.mint(repo, RUN, "scratch/warp/x.mjs", session_id="s1", sizing_rel=SIZING)
    directory = record_dir(repo, RUN)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    spool = Path(record.spool_dir(str(repo)))
    spool.mkdir(parents=True, exist_ok=True)
    entry = spool / ("sid1" + record.MINTED_SUFFIX)
    entry.write_bytes(json.dumps({"spool_id": "sid1", "run_id": RUN}).encode() + b"\n{}")
    return entry


def _failed_gate(tmp_path: Path, monkeypatch) -> tuple[dict, Path]:
    home = tmp_path / "sh"
    (home / "bin").mkdir(parents=True)
    monkeypatch.setattr(crr, "_is_windows", lambda: True)
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.family_advisory", lambda: (str(home), "")
    )
    out = asyncio.run(crr._content_root_resolve({}, None))
    assert "refusal" in out
    return {"ok": False, **out}, home / "bin" / f"{NAME}.exe"


def test_nested_gate_refusal_halts_outer_and_clears_minted(repo, tmp_path, monkeypatch):
    entry = _minted_run(repo)
    assert read_run_stage(repo, RUN)["stage"] == "minted" and entry.exists()
    assert run_token.minted_at(repo, RUN) is not None
    gate, exe = _failed_gate(tmp_path, monkeypatch)

    outcome = minted_bound.halt_on_tool_gate_refusal(repo, RUN, gate, sizing_rel=SIZING)

    assert outcome["status"] == "halted"
    assert outcome["exit_code"] != 0
    assert outcome["refusal"]["kind"] == "infrastructure_refusal"
    assert str(exe) in [launcher["path"] for launcher in outcome["refusal"]["launchers"]]
    assert str(exe) in outcome["halted_by"]["reason"]
    marker = halted_run.read_strict(record_dir(repo, RUN))
    assert marker["status"] == halted_run.STATUS_HALTED
    assert marker["halted"] == minted_bound.HALT_TOOL_GATE_REFUSED
    assert str(exe) in marker["reason"] and marker["exit_code"] != 0
    assert read_run_stage(repo, RUN)["stage"] == "halted"
    assert not entry.exists()
    assert run_token.minted_at(repo, RUN) is None


def test_the_returned_halt_lander_accepts_the_outcome(repo, tmp_path, monkeypatch):
    _minted_run(repo)
    gate, exe = _failed_gate(tmp_path, monkeypatch)
    outcome = minted_bound.halt_on_tool_gate_refusal(repo, RUN, gate, sizing_rel=SIZING)
    directory = record_dir(repo, RUN)
    (directory / halted_run.HALTED_FILE).unlink()
    assert land_returned_halt(directory, outcome, launched_at=0.0) is not None
    marker = halted_run.read_strict(directory)
    assert marker["halted"] == minted_bound.HALT_TOOL_GATE_REFUSED and str(exe) in marker["reason"]


def test_the_fire_outcome_of_a_refused_nested_gate_is_halted_nonzero_and_clears_minted(repo, tmp_path, monkeypatch):
    from coordinator_core.ops.workflow_fire import fire

    entry = _minted_run(repo)
    gate, exe = _failed_gate(tmp_path, monkeypatch)
    log = repo / "fire.log"
    text = json.dumps({"type": "result", "subtype": "success", "is_error": False,
                       "result": {"tool_gate": gate, "results": []}}) + "\n"
    log.write_text(text, encoding="utf-8")
    record_ = {
        "fire_id": "f" * 32, "pid": 999999, "state": "exited", "exit_code": 0, "log_path": str(log),
        "log_size_bytes": len(text), "started_at": 1_000_000.0, "status_checked_at": 1_000_060.0,
        "run_id": RUN, "repo_root": str(repo),
    }
    refreshed = fire._refresh_record_state(record_)
    assert refreshed["outcome"] == "halted" and refreshed["exit_code"] != 0
    assert str(exe) in refreshed["outcome_basis"]
    assert read_run_stage(repo, RUN)["stage"] == "halted"
    assert not entry.exists() and run_token.minted_at(repo, RUN) is None


def test_a_passing_gate_halts_nothing(repo):
    _minted_run(repo)
    assert minted_bound.halt_on_tool_gate_refusal(repo, RUN, {"ok": True, "path": "x"}) is None
    assert minted_bound.halt_on_tool_gate_refusal(repo, RUN, None) is None
    assert read_run_stage(repo, RUN)["stage"] == "minted"
    assert not (record_dir(repo, RUN) / halted_run.HALTED_FILE).exists()


def test_ok_false_without_a_typed_refusal_still_halts_with_a_typed_record(repo):
    _minted_run(repo)
    outcome = minted_bound.halt_on_tool_gate_refusal(repo, RUN, {"ok": False, "error": "gate exploded"})
    assert outcome["exit_code"] != 0
    assert outcome["refusal"]["kind"] == "infrastructure_refusal"
    assert "gate exploded" in outcome["refusal"]["message"]
    assert read_run_stage(repo, RUN)["stage"] == "halted"
