"""stage_receipts: atomic write, readback, and missing() including the Kira unknown-size replay."""

import subprocess
import json

import pytest

from coordinator_core.ops.dispatch_emit import run_truth_contract as rtc
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import stage_receipts as sr
from coordinator_core.ops.dispatch_emit.tests.test_run_terminality_op import (
    RUN,
    receipt_checkouts,
    warm_receipt_request,
)
from pathlib import Path


def test_write_then_read_roundtrip(tmp_path: Path) -> None:
    run = tmp_path / "state" / "warp" / "r1"
    path = sr.write_receipt(run, "sizing", "ok", "state/sizings/x.yaml")
    assert path == run / "receipts" / "sizing.json"
    assert not (tmp_path / "state" / "run-evidence").exists()
    rec = sr.read_receipt(run, "sizing")
    assert rec.stage == "sizing" and rec.run_id == "r1" and rec.verdict == "ok"
    assert rec.artifact == "state/sizings/x.yaml" and rec.at
    assert not list((run / "receipts").glob("*.tmp"))
    assert sr.has_receipts(run)
    assert not sr.has_receipts(tmp_path / "state" / "warp" / "none")


def test_unknown_stage_and_empty_verdict_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        sr.write_receipt(tmp_path, "skipped", "ok", None)
    with pytest.raises(ValueError):
        sr.write_receipt(tmp_path, "sizing", "", None)


def test_malformed_receipt_counts_as_missing(tmp_path: Path) -> None:
    (tmp_path / "receipts").mkdir()
    (tmp_path / "receipts" / "sizing.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "receipts" / "execute.json").write_text(json.dumps({"stage": "review"}), encoding="utf-8")
    assert sr.present(tmp_path) == ()


def test_missing_lists_unwritten_stages_for_the_arm(tmp_path: Path) -> None:
    for s in (rtc.STAGE_SIZING, rtc.STAGE_EXECUTE):
        sr.write_receipt(tmp_path, s, "ok", None)
    got = sr.missing(tmp_path, rtc.ARM_M_PLUS, "M")
    assert got == (rtc.STAGE_PLAN_REVIEW, rtc.STAGE_REVIEW, rtc.STAGE_TERMINAL_JUDGE, rtc.STAGE_REACHER)
    assert rtc.STAGE_KIRA not in got


def test_unknown_size_admits_every_mandatory_stage(tmp_path: Path) -> None:
    # The Kira bug: a staged resume seeds tshirt:null and the size gate excluded min_tshirt L.
    assert sr.missing(tmp_path, rtc.ARM_M_PLUS, None) == rtc.MANDATORY_STAGES
    assert rtc.STAGE_KIRA in sr.missing(tmp_path, rtc.ARM_M_PLUS, None)


def test_review_tier_label_standard_on_L_still_requires_kira(tmp_path: Path) -> None:
    # Register #20: L carries the 'standard' review-tier label; Kira keys on the t-shirt.
    assert rtc.STAGE_KIRA in sr.missing(tmp_path, rtc.ARM_M_PLUS, "L")
    assert sr.missing(tmp_path, rtc.ARM_M_PLUS, "standard") == rtc.MANDATORY_STAGES


def test_replay_kira_gate_admits_a_null_fire_time_size() -> None:
    from coordinator_core.ops.review_mint.tests import test_execute_review as t

    block = t._wave_block(t._ratio_review(kira_min="L"), executor_rows=4, tshirt_js="_gate?.tshirt")
    assert '((_gate?.tshirt) == null || ["L", "XL", "XXL"].includes(_gate?.tshirt))' in block
    assert "coordinator:overengineering-reviewer" in block


def test_op_writes_under_state_warp_and_refuses_bad_input(tmp_path: Path) -> None:
    import subprocess

    git_setup.run(["git", "init", "-q", str(tmp_path)], check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    out = sr._handler({"run_id": "r2", "stage": "kira", "verdict": "clean", "artifact": None}, repo_root=tmp_path / ".git")
    assert out == {"ok": True, "path": "state/warp/r2/receipts/kira.json"}
    assert not (tmp_path / "state" / "run-evidence").exists()
    assert sr.read_receipt(tmp_path / "state" / "warp" / "r2", "kira").verdict == "clean"
    assert sr._handler({"run_id": "../x", "stage": "kira", "verdict": "v"}, repo_root=tmp_path / ".git")["ok"] is False
    assert sr._handler({"run_id": "r2", "stage": "nope", "verdict": "v"}, repo_root=tmp_path / ".git")["ok"] is False
    assert sr._handler({"run_id": "r2"}, repo_root=None)["ok"] is False


def test_warm_receipt_writes_only_to_request_checkout(receipt_checkouts, warm_receipt_request):
    from coordinator_core.warm.server import UNTRUSTED_CALLER_ERROR

    common, primary, linked = receipt_checkouts
    run_dir = f"state/warp/{RUN}"
    path = f"{run_dir}/receipts/kira.json"
    params = {"run_id": RUN, "stage": "kira", "verdict": "clean"}

    refused = warm_receipt_request(primary, sr.OP_NAME, params, authenticated=False)
    assert refused["error"]["code"] == UNTRUSTED_CALLER_ERROR
    assert all(not (root / path).exists() for root in receipt_checkouts)

    invalid = {**params, "run_id": "../outside"}
    result = warm_receipt_request(linked, sr.OP_NAME, invalid)["result"]
    assert result["exit_code"] == 1
    assert json.loads(result["stdout"])["result"] == sr._handler(invalid, linked)

    result = warm_receipt_request(linked, sr.OP_NAME, params)["result"]
    assert result["exit_code"] == 0, result
    assert json.loads(result["stdout"])["result"] == {"ok": True, "path": path}
    assert (linked / path).is_file()
    assert sr.read_receipt(linked / run_dir, "kira").verdict == "clean"
    assert not (primary / path).exists()
    assert not (common / path).exists()

    result = warm_receipt_request(primary, sr.OP_NAME, {**params, "verdict": "revised"})["result"]
    assert result["exit_code"] == 0, result
    assert json.loads(result["stdout"])["result"] == {"ok": True, "path": path}
    assert sr.read_receipt(primary / run_dir, "kira").verdict == "revised"
    assert sr.read_receipt(linked / run_dir, "kira").verdict == "clean"
    assert not (common / path).exists()
