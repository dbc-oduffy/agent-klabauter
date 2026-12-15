"""A fire whose every segment halt is an intentional plan park resolves `parked`, exit 0, with a same-lineage continuation."""
from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.workflow_fire import fire

SIZING = f"{fire.record_homes.home_rel('sizings')}/2026-12/x.yaml"
PARK = {"halted": "parked", "plan": "docs/plans/2026-12/p.md", "sizing": SIZING, "run_id": "run-p"}
OTHER = {"segment": "s", "leg": "s", "halted": "repo.tool-gate"}


def _record(tmp_path: Path, **overrides) -> dict:
    text = json.dumps({"type": "result", "subtype": "success", "is_error": False}) + "\n"
    log = tmp_path / "fire.log"
    log.write_text(text, encoding="utf-8")
    record = {
        "fire_id": "p" * 32, "pid": 999999, "state": "exited", "exit_code": 0, "log_path": str(log),
        "log_size_bytes": len(text), "started_at": 1_000_000.0, "status_checked_at": 1_000_060.0,
        "run_id": "run-p", "repo_root": str(tmp_path),
    }
    record.update(overrides)
    return record


def _stage(tmp_path: Path) -> None:
    run_dir = tmp_path / "state" / "warp" / "run-p"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"stage": "staged"}), encoding="utf-8")


def test_all_parked_is_parked_exit_zero_with_same_lineage_continuation(tmp_path):
    _stage(tmp_path)
    refreshed = fire._refresh_record_state(_record(tmp_path, segment_halts=[PARK]))
    assert refreshed["outcome"] == "parked"
    assert refreshed["exit_code"] == 0
    basis = refreshed["outcome_basis"]
    assert "docs/plans/2026-12/p.md" in basis and "resume_run_id" in basis and "run-p" in basis


def test_mixed_halts_stay_halted_with_nonzero_exit(tmp_path):
    _stage(tmp_path)
    refreshed = fire._refresh_record_state(_record(tmp_path, segment_halts=[PARK, OTHER]))
    assert refreshed["outcome"] == "halted" and refreshed["exit_code"] != 0


def test_no_sizing_resolvable_stays_parked_and_names_the_missing_sizing(tmp_path):
    _stage(tmp_path)
    park = {k: v for k, v in PARK.items() if k != "sizing"}
    refreshed = fire._refresh_record_state(_record(tmp_path, segment_halts=[park]))
    assert refreshed["outcome"] == "parked" and refreshed["exit_code"] == 0
    assert "no sizing resolvable" in refreshed["outcome_basis"] and "resume_run_id" not in refreshed["outcome_basis"]


def test_a_prior_halted_record_reclassifies_to_parked(tmp_path):
    _stage(tmp_path)
    stale = _record(tmp_path, segment_halts=[PARK], outcome="halted", outcome_basis="old", exit_code=1,
                    driver_exit_code=0, _annotation_version=fire._ANNOTATION_VERSION - 1)
    refreshed = fire._refresh_record_state(stale)
    assert refreshed["outcome"] == "parked" and refreshed["exit_code"] == 0
