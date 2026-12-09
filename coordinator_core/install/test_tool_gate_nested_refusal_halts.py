"""A Windows-shaped canonical settings home lacking the resolver .exe, reached through an inherited legacy env,
yields one typed refusal naming the canonical path, and that refusal halts the outer run (nonzero, halted marker,
minted marker cleared)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from coordinator_core import _settings_home as sh
from coordinator_core.ask_spool import minted_bound, record
from coordinator_core.ops import content_root_resolve as crr
from coordinator_core.ops.dispatch_emit import halted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage, record_dir

RUN = "ask-20261208T000000-c4c4c4"


def test_missing_exe_under_drifted_env_halts_the_outer_run(tmp_path, monkeypatch):
    home = tmp_path / "home"
    canonical = home / sh.SETTINGS_DIR_NAME
    (canonical / "bin").mkdir(parents=True)
    (home / sh.LEGACY_SETTINGS_DIR_NAME).mkdir()
    monkeypatch.setenv("CLAUDE_HOME", str(home))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home / sh.LEGACY_SETTINGS_DIR_NAME))
    monkeypatch.setattr(crr, "_is_windows", lambda: True)
    monkeypatch.setattr(
        "coordinator_core.resolve_coordinator_clone.family_advisory", lambda: (str(canonical), "")
    )

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    run_token.mint(repo, RUN, "scratch/warp/x.mjs", session_id="s1", sizing_rel="state/sizings/c4.yaml")
    directory = record_dir(repo, RUN)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    spool = Path(record.spool_dir(str(repo)))
    spool.mkdir(parents=True, exist_ok=True)
    entry = spool / ("sid1" + record.MINTED_SUFFIX)
    entry.write_bytes(json.dumps({"spool_id": "sid1", "run_id": RUN}).encode() + b"\n{}")

    out = asyncio.run(crr._content_root_resolve({}, None))
    exe = canonical / "bin" / "resolve-coordinator-clone.exe"
    assert "reason=drift" in out["settings_home_selection"]
    assert [launcher["path"] for launcher in out["refusal"]["launchers"]].count(str(exe)) == 1
    assert not (home / sh.LEGACY_SETTINGS_DIR_NAME / "bin").exists()

    outcome = minted_bound.halt_on_tool_gate_refusal(repo, RUN, {"ok": False, **out})

    assert outcome["status"] == "halted" and outcome["exit_code"] != 0
    assert outcome["refusal"]["kind"] == "infrastructure_refusal"
    assert str(exe) in outcome["halted_by"]["reason"]
    marker = halted_run.read_strict(record_dir(repo, RUN))
    assert marker["status"] == halted_run.STATUS_HALTED and marker["exit_code"] != 0
    assert read_run_stage(repo, RUN)["stage"] == "halted"
    assert not entry.exists() and run_token.minted_at(repo, RUN) is None


def _fire_record(repo: Path, result: dict) -> dict:
    log = repo / "fire.log"
    text = json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": result}) + "\n"
    log.write_text(text, encoding="utf-8")
    return {
        "fire_id": "f" * 32, "pid": 999999, "state": "exited", "exit_code": 0, "log_path": str(log),
        "log_size_bytes": len(text), "started_at": 1_000_000.0, "status_checked_at": 1_000_060.0,
        "run_id": RUN, "repo_root": str(repo),
    }


def _minted_repo(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    run_token.mint(repo, RUN, "scratch/warp/x.mjs", session_id="s1", sizing_rel="state/sizings/c4.yaml")
    directory = record_dir(repo, RUN)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
    spool = Path(record.spool_dir(str(repo)))
    spool.mkdir(parents=True, exist_ok=True)
    entry = spool / ("sid1" + record.MINTED_SUFFIX)
    entry.write_bytes(json.dumps({"spool_id": "sid1", "run_id": RUN}).encode() + b"\n{}")
    return repo, entry


def test_fire_with_a_refused_nested_tool_gate_is_halted_nonzero_and_clears_the_marker(tmp_path):
    from coordinator_core.ops.workflow_fire import fire

    repo, entry = _minted_repo(tmp_path)
    exe = tmp_path / "bin" / "resolve-coordinator-clone.exe"
    gate = {"ok": False, "refusal": {
        "kind": "infrastructure_refusal", "reason": "missing_launcher", "launchers": [{"path": str(exe)}],
        "remedy": "install the resolver family", "message": f"missing launcher {exe}"}}
    refreshed = fire._refresh_record_state(_fire_record(repo, {"tool_gate": gate, "results": []}))

    assert refreshed["outcome"] == "halted" and refreshed["exit_code"] != 0
    assert str(exe) in refreshed["outcome_basis"]
    assert read_run_stage(repo, RUN)["stage"] == "halted"
    assert halted_run.read_strict(record_dir(repo, RUN))["status"] == halted_run.STATUS_HALTED
    assert not entry.exists() and run_token.minted_at(repo, RUN) is None


def test_fire_with_a_passing_tool_gate_is_not_halted_by_it(tmp_path):
    from coordinator_core.ops.workflow_fire import fire

    repo, entry = _minted_repo(tmp_path)
    outcome, _, _, _ = fire._classify_outcome(_fire_record(repo, {"tool_gate": {"ok": True}, "results": []}))
    assert outcome != "halted" and entry.exists()
