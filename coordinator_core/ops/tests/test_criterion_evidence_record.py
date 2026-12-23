"""criterion_evidence.record: registration, sidecar round-trip, refusals, and the rejudge route
pointing the judge at the recorded entry."""

from __future__ import annotations

import hashlib

import pytest

from coordinator_core import ipc
from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.op_scopes import OP_KEY_SCOPE
from coordinator_core.ops import _registry_map
from coordinator_core.ops.criterion_evidence import _criterion_evidence_record as record
from coordinator_core.ops.criterion_evidence import REVIEW_ROW_FIELDS
from coordinator_core.ops.dispatch_emit.reverify_delivery import compose_rejudge_script
from coordinator_core.ops.dispatch_emit.tests.test_emit_judge_reads_register import _fragment
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS
from coordinator_core.ops.plan_tasks_mutate import (
    evidence_sidecar_path,
    has_recorded_evidence,
    read_criterion_evidence,
    read_row_evidence,
)
from coordinator_core.ops.tests.test_plan_tasks_mutate import _make_git_repo, _seed_plan
from pathlib import Path

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _setup(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "e.md", "")
    plan.write_text("---\nplan_id: p1\n---\nbody\n", encoding="utf-8")
    out = tmp_path / "e2e.txt"
    out.write_text("running 4 tests\n4 passed (3.1s)\n", encoding="utf-8")
    return repo, plan, out


def _params(plan, out, **extra):
    return {"plan_path": str(plan), "clause": "e2e checks pass", "command": "npx playwright test",
            "output_path": str(out), "exit_code": 0, **extra}


def test_registration_surfaces() -> None:
    assert ipc._REGISTRY.get("criterion_evidence.record") is not None
    assert _registry_map.OP_MODULE_MAP["criterion_evidence.record"] == "coordinator_core.ops.criterion_evidence"
    assert OP_KEY_SCOPE["criterion_evidence.record"] == "common_dir"
    assert OP_CLASSIFICATION["criterion_evidence.record"] is OpClass.MUTATING


def test_record_round_trips_and_leaves_plan_and_rows_alone(tmp_path: Path) -> None:
    repo, plan, out = _setup(tmp_path)
    before = plan.read_bytes()
    res = record(_params(plan, out, exit_code=0), repo_root=repo / ".git")
    assert res["recorded"] is True and res["output_sha256"] == hashlib.sha256(out.read_bytes()).hexdigest()
    (entry,) = read_criterion_evidence(plan)
    assert entry["clause"] == "e2e checks pass" and entry["exit_code"] == 0
    assert "4 passed" in entry["output_tail"] and "status" not in entry
    assert plan.read_bytes() == before and read_row_evidence(plan) == {}
    assert has_recorded_evidence(plan)


def test_output_path_is_stored_repo_relative_only_inside_the_repo(tmp_path: Path) -> None:
    (tmp_path / "work").mkdir()
    repo, plan, _ = _setup(tmp_path / "work")
    inside = repo / "logs" / "e2e.txt"
    inside.parent.mkdir()
    inside.write_text("4 passed\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("4 passed\n", encoding="utf-8")
    for out in (inside, outside):
        assert record(_params(plan, out), repo_root=repo / ".git")["recorded"] is True
    stored = [entry["output_path"] for entry in read_criterion_evidence(plan)]
    assert stored == ["logs/e2e.txt", outside.resolve().as_posix()]


def test_refusals_write_no_sidecar(tmp_path: Path) -> None:
    repo, plan, out = _setup(tmp_path)
    empty = tmp_path / "empty.txt"
    empty.write_text("  \n", encoding="utf-8")
    for bad in (
        _params(plan, out, clause=""),
        _params(plan, out, command=None),
        _params(plan, tmp_path / "missing.txt"),
        _params(plan, empty),
        _params(plan, out, exit_code="0"),
        _params(plan, out, exit_code=None),
        _params(repo / "docs" / "plans" / "nope.md", out),
    ):
        assert "error" in record(bad, repo_root=repo / ".git")
    assert not evidence_sidecar_path(plan).exists()


def _review(**over):
    return {"leg": "coordinator:code-reviewer", "plan_id": "p1", "findings_count": 2,
            "max_severity": "P1", "applied": 1, **over}


def _load(plan):
    import yaml
    return yaml.safe_load(evidence_sidecar_path(plan).read_text(encoding="utf-8"))


def test_reviews_round_trip_appends_and_leaves_other_keys(tmp_path: Path) -> None:
    repo, plan, out = _setup(tmp_path)
    record(_params(plan, out), repo_root=repo / ".git")
    before = _load(plan)
    res = record({"plan_path": str(plan), "reviews": [_review()]}, repo_root=repo / ".git")
    assert res == {"recorded": True, "sidecar": evidence_sidecar_path(plan).name, "reviews": 1}
    after = _load(plan)
    (row,) = after["reviews"]
    assert set(row) == {*REVIEW_ROW_FIELDS, "recorded_at"} and row["max_severity"] == "P1"
    assert after["criterion_evidence"] == before["criterion_evidence"]


def test_reviews_two_calls_append_never_replace(tmp_path: Path) -> None:
    repo, plan, _ = _setup(tmp_path)
    record({"plan_path": str(plan), "reviews": [_review(leg="a"), _review(leg="b", max_severity=None)]},
           repo_root=repo / ".git")
    record({"plan_path": str(plan), "reviews": [_review(leg="c")]}, repo_root=repo / ".git")
    assert [r["leg"] for r in _load(plan)["reviews"]] == ["a", "b", "c"]


def test_reviews_refusals_write_no_sidecar(tmp_path: Path) -> None:
    repo, plan, out = _setup(tmp_path)
    missing = _review()
    del missing["applied"]
    for bad in (
        [missing],
        [{**_review(), "extra": 1}],
        [_review(findings_count=True)],
        [_review(applied=-1)],
        [_review(max_severity="P9")],
        [_review(leg="")],
        [],
    ):
        assert "error" in record({"plan_path": str(plan), "reviews": bad}, repo_root=repo / ".git")
    assert "error" in record({**_params(plan, out), "reviews": [_review()]}, repo_root=repo / ".git")
    assert not evidence_sidecar_path(plan).exists()


def test_reviews_only_sidecar_is_not_recorded_evidence(tmp_path: Path) -> None:
    repo, plan, _ = _setup(tmp_path)
    record({"plan_path": str(plan), "reviews": [_review()]}, repo_root=repo / ".git")
    assert not has_recorded_evidence(plan)


def _rejudge(plan, repo) -> str:
    return compose_rejudge_script(
        fragment=_fragment(),
        stage_schemas={**_STAGE_SCHEMAS, "judge-result": {"type": "object"}},
        plan_path=str(plan), plan_id="p1", run_base_sha="a" * 40, head_sha="b" * 40, repo_root=repo,
    )


def test_rejudge_points_judge_at_sidecar_only_once_evidence_exists(tmp_path: Path) -> None:
    repo, plan, out = _setup(tmp_path)
    before = _rejudge(plan, repo)
    assert "criterion_evidence.record" in before  # the preamble names the door regardless
    assert f"row_evidence: {evidence_sidecar_path(plan).name}" not in before
    record(_params(plan, out), repo_root=repo / ".git")
    assert f"row_evidence: {str(plan.with_name(evidence_sidecar_path(plan).name)).replace(chr(92), '/')}" in _rejudge(plan, repo)


def test_review_rows_follow_the_registered_ask_spine(tmp_path):
    repo, _, out = _setup(tmp_path)
    run = repo / "state/warp/ask-20261125T135646-3a26bc"
    run.mkdir(parents=True)
    (run / "run.json").write_text('{"sizing_rel":"state/sizings/2026-11/elm.yaml"}')
    plan = run / "elm.spine.md"
    plan.write_text("issued plan")
    other = run / "other.spine.md"
    other.write_text("unrelated plan")
    for path in (other, plan):
        result = record({"plan_path": str(path), "reviews": [_review()]}, repo_root=repo)
        assert result.get("recorded", False) == (path == plan)
    assert "error" in record(_params(plan, out), repo_root=repo)
    assert not evidence_sidecar_path(other).exists()
    assert _load(plan)["reviews"][0]["leg"] == _review()["leg"]
