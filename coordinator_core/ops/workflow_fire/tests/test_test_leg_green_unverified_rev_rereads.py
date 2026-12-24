"""A green test leg whose own_tree.at differs from the pinned measured sha re-reads the revision instead of erroring."""

import json
import subprocess

from coordinator_core.ops.workflow_fire import headless
from coordinator_core.testing import git_setup


def _git(root, *args):
    return git_setup.run(["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout.strip()


def _repo(tmp_path, *, product_same):
    _git(tmp_path, "init", "-q")
    (tmp_path / "prod.py").write_text("x = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "prod.py")
    _git(tmp_path, "commit", "-q", "-m", "pinned")
    pinned = _git(tmp_path, "rev-parse", "HEAD")
    if not product_same:
        (tmp_path / "prod.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "other.txt").write_text("halt\n", encoding="utf-8")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-q", "-m", "halt")
    return pinned, _git(tmp_path, "rev-parse", "HEAD")


def _run(tmp_path, monkeypatch, pinned, leg_at, measured, exit_code=0):
    run_dir = tmp_path / "state/warp/r1"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(
        json.dumps({"test_targets": ["tests/test_a.py"], "review_declared_paths": ["prod.py"]}), encoding="utf-8")
    measured = {**measured, "own_tree": {"at": leg_at, "overlaid": []}}

    def fake(repo, output, artifacts, targets, base, timeout, baseline_output=None, **_pin):
        output.write_text(json.dumps(measured), encoding="utf-8")
        return exit_code, dict(measured)

    monkeypatch.setattr(headless, "_run_pinned_test_leg", fake)
    monkeypatch.setattr(headless, "_record_measured_rev", lambda *_a, **_k: (pinned, None))
    params = {"targets": ["tests/test_a.py"], "out_path": "state/warp/r1/test-leg.json"}
    result = headless._verify_test_leg(params, str(tmp_path), tmp_path / "art", 60, run_id="r1")
    return result, json.loads((run_dir / "test-leg.json").read_text(encoding="utf-8"))


GREEN = {"status": "pass", "tests_run": 17, "tests_failed": 0}


def test_green_leg_whose_measured_rev_holds_the_same_product_keeps_its_pass(tmp_path, monkeypatch):
    pinned, leg_at = _repo(tmp_path, product_same=True)
    result, saved = _run(tmp_path, monkeypatch, pinned, leg_at, GREEN)
    assert result["status"] == "pass"
    assert result["measured_rev_check"]["state"] == "reconciled"
    assert saved["status"] == "pass"


def test_green_leg_whose_rev_cannot_be_reconciled_is_flagged_not_errored(tmp_path, monkeypatch):
    pinned, leg_at = _repo(tmp_path, product_same=False)
    result, saved = _run(tmp_path, monkeypatch, pinned, leg_at, GREEN)
    assert result["status"] == "pass"
    assert result["measured_rev_check"]["state"] == "unreconciled"
    assert result["measured_rev_check"]["differing_paths"] == ["prod.py"]
    assert saved["measured_rev_check"]["state"] == "unreconciled"


def test_failing_leg_with_a_rev_mismatch_still_errors(tmp_path, monkeypatch):
    pinned, leg_at = _repo(tmp_path, product_same=True)
    failing = {"status": "fail", "tests_run": 3, "tests_failed": 1}
    result, _saved = _run(tmp_path, monkeypatch, pinned, leg_at, failing)
    assert result["status"] == "error"


def test_zero_run_leg_with_a_rev_mismatch_still_errors(tmp_path, monkeypatch):
    pinned, leg_at = _repo(tmp_path, product_same=True)
    result, _saved = _run(tmp_path, monkeypatch, pinned, leg_at, {"status": "pass", "tests_run": 0, "tests_failed": 0})
    assert result["status"] == "error"


def test_nonzero_exit_leg_with_a_rev_mismatch_still_errors(tmp_path, monkeypatch):
    pinned, leg_at = _repo(tmp_path, product_same=True)
    result, _saved = _run(tmp_path, monkeypatch, pinned, leg_at, GREEN, exit_code=1)
    assert result["status"] == "error"
