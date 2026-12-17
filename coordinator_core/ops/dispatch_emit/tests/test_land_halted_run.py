"""dispatch.land_halted_run lands a halted run only on a green, fresh scoped leg, composing land_remainder and the landing record."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.authz.classification import OP_CLASSIFICATION, OpClass
from coordinator_core.git import commit
from coordinator_core.op_scopes import _OP_KEY_SCOPE
from coordinator_core.ops._registry_map import OP_MODULE_MAP
from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, halted_run_landed, land_halted_run
from coordinator_core.ops.dispatch_emit import land_remainder
from coordinator_core.ops.dispatch_emit import land_remainder_writeset as writeset

RUN = "warp-test-run"
WITHHELD = "pkg/mod.py"
SHA = "a" * 40


@pytest.fixture
def run(tmp_path, monkeypatch):
    run_dir = tmp_path / "state" / RUN
    run_dir.mkdir(parents=True)
    (tmp_path / "pkg").mkdir()
    (tmp_path / WITHHELD).write_text("x = 1\n", encoding="utf-8")
    monkeypatch.setattr(ask_contract, "record_dir", lambda root, run_id: run_dir)
    monkeypatch.setattr(writeset, "dirty_declared", lambda root, run_id: ([WITHHELD], []))
    monkeypatch.setattr(commit, "checkin_blob_sha", lambda root, rel: "blob-1")
    (run_dir / halted_run.HALTED_FILE).write_text(json.dumps({"halted": True, "status": "halted"}), encoding="utf-8")
    return run_dir


def _leg(run_dir: Path, **over: object) -> None:
    leg = {"status_after": "pass", "tests_run": 3, "failing": [], "tested_blobs": {WITHHELD: "blob-1"}, **over}
    (run_dir / land_halted_run.TEST_LEG_FILE).write_text(json.dumps(leg), encoding="utf-8")


def _calls(monkeypatch, landed: dict, recorded: dict) -> dict:
    seen: dict = {"land": [], "record": []}
    monkeypatch.setattr(land_remainder, "land", lambda root, params: seen["land"].append(params) or landed)
    monkeypatch.setattr(halted_run_landed, "_handler", lambda params, root: seen["record"].append(params) or recorded)
    return seen


def test_op_is_registered_classified_and_scoped():
    assert OP_MODULE_MAP["dispatch.land_halted_run"] == "coordinator_core.ops.dispatch_emit.land_halted_run"
    assert OP_CLASSIFICATION["dispatch.land_halted_run"] is OpClass.MUTATING
    assert _OP_KEY_SCOPE["dispatch.land_halted_run"] == "common_dir"


def test_green_fresh_leg_lands_and_records_with_the_commit_sha(run, tmp_path, monkeypatch):
    _leg(run)
    seen = _calls(monkeypatch, {"landed": True, "sha": SHA, "paths": [WITHHELD], "landed_chunks": ["C1"]},
                  {"ok": True, "recorded": "state/x/halted.json"})
    out = land_halted_run.land(tmp_path, {"run_id": RUN, "session_id": "s-1"})
    assert out["ok"] is True and out["landed"] is True and out["sha"] == SHA
    assert seen["land"] == [{"run_id": RUN}]
    assert seen["record"] == [{"run_id": RUN, "sha": SHA, "session_id": "s-1"}]


@pytest.mark.parametrize(("extra", "lands"), [("docs/research/x/synthesis.md", True), ("pkg/other.py", False)])
def test_an_unstamped_document_is_not_drift_but_unstamped_code_is(run, tmp_path, monkeypatch, extra, lands):
    _leg(run)
    (tmp_path / extra).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / extra).write_text("x\n", encoding="utf-8")
    monkeypatch.setattr(writeset, "dirty_declared", lambda root, run_id: ([WITHHELD, extra], []))
    _calls(monkeypatch, {"landed": True, "sha": SHA}, {"ok": True, "recorded": "state/x/halted.json"})
    assert land_halted_run.land(tmp_path, {"run_id": RUN})["ok"] is lands


def test_a_run_with_no_halt_marker_is_refused_and_nothing_lands(run, tmp_path, monkeypatch):
    (run / halted_run.HALTED_FILE).unlink()
    _leg(run)
    seen = _calls(monkeypatch, {"landed": True, "sha": SHA}, {"ok": True})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is False and out["refused"] == land_halted_run.REFUSED_NOT_HALTED
    assert seen == {"land": [], "record": []}


def test_a_missing_leg_is_refused_naming_the_hand_command(run, tmp_path, monkeypatch):
    seen = _calls(monkeypatch, {"landed": True, "sha": SHA}, {"ok": True})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["refused"] == land_halted_run.REFUSED_NO_FRESH_GREEN_LEG
    assert "coordinator_core.ops.test_leg_run" in out["error"]
    assert seen == {"land": [], "record": []}


@pytest.mark.parametrize("over", [
    {"status_after": "fail", "failing": ["t.py::a"]},
    {"tests_run": 0},
    {"tested_blobs": {WITHHELD: "older-blob"}},
    {"tested_blobs": {}},
])
def test_a_red_empty_or_stale_leg_is_refused_and_nothing_lands(run, tmp_path, monkeypatch, over):
    _leg(run, **over)
    seen = _calls(monkeypatch, {"landed": True, "sha": SHA}, {"ok": True})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is False and out["refused"] == land_halted_run.REFUSED_NO_FRESH_GREEN_LEG
    assert seen == {"land": [], "record": []}


def test_a_land_remainder_refusal_is_returned_verbatim_and_nothing_is_recorded(run, tmp_path, monkeypatch):
    _leg(run)
    refusal = {"landed": False, "sha": None, "refused": "commit-refused", "error": "boom"}
    seen = _calls(monkeypatch, refusal, {"ok": True})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is False and out["refused"] == "commit-refused" and out["error"] == "boom"
    assert seen["record"] == []


def test_a_commit_that_could_not_be_recorded_is_not_ok_and_names_the_sha(run, tmp_path, monkeypatch):
    _leg(run)
    _calls(monkeypatch, {"landed": True, "sha": SHA, "paths": [WITHHELD]}, {"ok": False, "error": "marker moved"})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is False and out["landed"] is False
    assert out["refused"] == land_halted_run.REFUSED_NOT_RECORDED and out["landed_sha"] == SHA


@pytest.fixture
def leg_run(run, monkeypatch):
    """A halted run with a manifest, a run base and test targets; `_detached_reply` is recorded, never spawned."""
    from coordinator_core.ops import dispatch_test_leg as dtl

    (run / "manifest.json").write_text(json.dumps({"run_id": RUN, "plan_id": "plan-1"}), encoding="utf-8")
    marker = json.loads((run / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
    (run / halted_run.HALTED_FILE).write_text(json.dumps({**marker, halted_run.HALT_RUN_BASE_FIELD: SHA}), encoding="utf-8")
    monkeypatch.setattr(dtl, "_plan_test_targets", lambda plan_file, root=None: ["pkg/test_mod.py"])
    spawned: list = []

    def _reply(plan_file, root, plan_id, sha, targets):
        spawned.append((plan_file.name, sha, targets))
        return {"status": "test-leg-started", "job_id": "tlj-1", "receipt_path": "r.json"}

    monkeypatch.setattr(dtl, "_detached_reply", _reply)
    return spawned


def test_no_fresh_leg_starts_the_detached_scoped_leg_and_replies_test_leg_started(run, leg_run, tmp_path, monkeypatch):
    seen = _calls(monkeypatch, {"landed": True, "sha": SHA}, {"ok": True})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is False and out["landed"] is False
    assert out["refused"] == "test-leg-started" and out["job_id"] == "tlj-1"
    assert leg_run == [("manifest.json", SHA, ["pkg/test_mod.py"])]
    assert seen == {"land": [], "record": []}


def test_a_recall_with_an_ended_green_leg_on_matching_blobs_lands(run, leg_run, tmp_path, monkeypatch):
    _leg(run)
    seen = _calls(monkeypatch, {"landed": True, "sha": SHA, "paths": [WITHHELD]}, {"ok": True, "recorded": "x"})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is True and out["sha"] == SHA
    assert leg_run == [] and seen["land"] == [{"run_id": RUN}]


def test_an_ended_red_leg_over_the_current_tree_refuses_naming_the_failures_without_respawning(run, leg_run, tmp_path, monkeypatch):
    from coordinator_core.ops import test_leg_job

    _leg(run, status_after="fail", failing=["pkg/test_mod.py::test_a"], measured_at="2999-01-01T00:00:00+00:00")
    monkeypatch.setattr(test_leg_job, "journaled_verdict", lambda plan_file, root: {"state": "done"})
    seen = _calls(monkeypatch, {"landed": True, "sha": SHA}, {"ok": True})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is False and out["refused"] == "test-leg-red" and "pkg/test_mod.py::test_a" in out["error"]
    assert leg_run == [] and seen == {"land": [], "record": []}


def test_an_ended_red_leg_older_than_the_tree_is_remeasured(run, leg_run, tmp_path, monkeypatch):
    from coordinator_core.ops import test_leg_job

    _leg(run, status_after="fail", failing=["t::a"], measured_at="2000-01-01T00:00:00+00:00")
    monkeypatch.setattr(test_leg_job, "journaled_verdict", lambda plan_file, root: {"state": "done"})
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["refused"] == "test-leg-started" and len(leg_run) == 1


def test_a_failed_spawn_is_a_non_raising_refusal(run, leg_run, tmp_path, monkeypatch):
    from coordinator_core.ops import dispatch_test_leg as dtl

    def _boom(*a, **k):
        raise OSError("no spawn")

    monkeypatch.setattr(dtl, "_detached_reply", _boom)
    out = land_halted_run.land(tmp_path, {"run_id": RUN})
    assert out["ok"] is False and out["refused"] == "test-leg-not-started" and "no spawn" in out["error"]


def test_an_unsafe_run_id_is_refused(tmp_path):
    out = land_halted_run.land(tmp_path, {"run_id": "../x"})
    assert out["ok"] is False and out["refused"] == "run-id-unsafe"
