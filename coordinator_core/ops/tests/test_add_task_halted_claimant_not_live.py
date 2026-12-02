"""add-task: a claimant run whose halted.json marker ended or handed off holds no claim."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from coordinator_core.ops.plan_tasks_mutate import _live_peer_claims

PATH = "pkg/chunker_registry.py"


def _run_id(tag: str) -> str:
    return f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}-{tag}"


def _claim(root: Path, run_id: str, *, stage: str | None, marker: dict | None) -> None:
    rec = root / "state" / "warp" / run_id
    rec.mkdir(parents=True)
    (rec / "manifest.json").write_text(json.dumps({"rows": [{"writes": [PATH]}]}), encoding="utf-8")
    if stage is not None:
        (rec / "run-stage.json").write_text(json.dumps({"stage": stage}), encoding="utf-8")
    if marker is not None:
        (rec / "halted.json").write_text(json.dumps(marker), encoding="utf-8")


def _check(root: Path) -> dict | None:
    return _live_peer_claims(root, _run_id("me0000"), {"writes": [PATH]})


def test_resumed_test_infra_failure_and_halted_dependents_unstarted_claimants_are_admitted(tmp_path: Path) -> None:
    _claim(tmp_path, _run_id("2dc7fe"), stage="resumed", marker={"status": "resumed", "halted": "test_infra_failure"})
    _claim(tmp_path, _run_id("1212c3"), stage="executing", marker={"status": "halted", "halted": "dependents_unstarted"})
    _claim(tmp_path, _run_id("aaaaaa"), stage="landed", marker=None)
    assert _check(tmp_path) is None


def test_live_claimant_without_a_halt_marker_still_refuses(tmp_path: Path) -> None:
    _claim(tmp_path, _run_id("2dc7fe"), stage="resumed", marker={"status": "resumed", "halted": "test_infra_failure"})
    live = _run_id("bbbbbb")
    _claim(tmp_path, live, stage="executing", marker=None)
    refusal = _check(tmp_path)
    assert refusal is not None
    assert refusal["owners"][PATH][live] == "executing"


def test_cleared_halt_marker_leaves_the_stage_to_decide(tmp_path: Path) -> None:
    run = _run_id("cccccc")
    _claim(tmp_path, run, stage="executing", marker={"status": "running"})
    refusal = _check(tmp_path)
    assert refusal is not None and refusal["owners"][PATH] == {run: "executing"}


def test_unreadable_halt_marker_leaves_the_stage_to_decide(tmp_path: Path) -> None:
    run = _run_id("dddddd")
    _claim(tmp_path, run, stage="executing", marker=None)
    (tmp_path / "state" / "warp" / run / "halted.json").write_text("{not json", encoding="utf-8")
    assert _check(tmp_path) is not None


def test_claimant_runs_reports_halted_for_a_resumed_marker(tmp_path: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc

    run = _run_id("eeeeee")
    _claim(tmp_path, run, stage="resumed", marker={"status": "resumed", "halted": "test_infra_failure"})
    assert hrc.claimant_runs(tmp_path, _run_id("me0000"), [PATH]) == {PATH: {run: "halted"}}
