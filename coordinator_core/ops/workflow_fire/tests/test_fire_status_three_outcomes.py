"""fire_status keeps wrapper success, terminal halt commit and product landing distinct; only a landing is clean."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import fire

RUN = "run-three"
HALT_COMMIT = "8cc63dd7b0000000000000000000000000000000"


def _envelope(subtype: str = "success", **extra) -> str:
    return json.dumps({"type": "result", "subtype": subtype, "is_error": subtype != "success", **extra}) + "\n"


def _record(tmp_path: Path, log_text: str) -> dict:
    log = tmp_path / "fire.log"
    log.write_text(log_text, encoding="utf-8")
    return {
        "fire_id": "e" * 32, "pid": 999999, "state": "exited", "exit_code": 0, "log_path": str(log),
        "log_size_bytes": len(log_text), "started_at": 1_000_000.0, "status_checked_at": 1_000_060.0,
        "run_id": RUN, "repo_root": str(tmp_path),
    }


def _stage(tmp_path: Path, stage: str, **extra) -> Path:
    run_dir = tmp_path / "state" / "warp" / RUN
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run-stage.json").write_text(json.dumps({"stage": stage, **extra}), encoding="utf-8")
    return run_dir


def test_wrapper_success_with_a_staged_run_is_not_landed(tmp_path) -> None:
    _stage(tmp_path, "staged")

    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope()))

    assert refreshed["outcome"] == "not_landed"
    assert "'staged'" in refreshed["outcome_basis"]


def test_a_terminal_halt_commit_is_not_landed_and_not_clean(tmp_path) -> None:
    run_dir = _stage(tmp_path, "halted")
    (run_dir / "halted.json").write_text(
        json.dumps({"status": "halted", "halted": "empty_agents", "sha": HALT_COMMIT}), encoding="utf-8")

    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope()))

    assert refreshed["outcome"] == "not_landed"
    assert refreshed["outcome"] != "clean"
    assert "'halted'" in refreshed["outcome_basis"]


def test_only_a_product_landing_is_clean(tmp_path) -> None:
    _stage(tmp_path, "landed")

    refreshed = fire._refresh_record_state(_record(tmp_path, _envelope()))

    assert refreshed["outcome"] == "clean"


def test_the_three_outcomes_are_pairwise_distinct(tmp_path) -> None:
    seen = {}
    for name, stage in (("wrapper", "staged"), ("halt", "halted"), ("landing", "landed")):
        root = tmp_path / name
        root.mkdir()
        _stage(root, stage)
        refreshed = fire._refresh_record_state(_record(root, _envelope()))
        seen[name] = (refreshed["outcome"], refreshed["outcome_basis"])

    assert seen["landing"][0] == "clean"
    assert seen["wrapper"][0] == seen["halt"][0] == "not_landed"
    assert seen["wrapper"][1] != seen["halt"][1]


@pytest.mark.parametrize("stage", ["staged", "halted"])
def test_a_nonlanded_stage_never_reads_landed_even_with_a_landing_free_record(tmp_path, stage) -> None:
    _stage(tmp_path, stage)

    outcome, basis, _, _ = fire._classify_outcome(_record(tmp_path, _envelope()))

    assert outcome in ("not_landed", "halted") and outcome != "clean" and basis
