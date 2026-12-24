"""dispatch.test_leg reads the recorded test verdict into a whole-diff-review-result."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.ops import dispatch_test_leg as leg
from coordinator_core.ops.dispatch_emit.verdict_supersession import record_tests_supersession
from coordinator_core.testing import git_setup
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

PLAN_ID = "pln-test-leg-fixture-000001"
RESULT_KEYS = {"sidecar_path", "agent_type", "verdict", "findings", "rebuild_recommended", "em_may_think_differently"}


@pytest.fixture(autouse=True)
def _own_scratch_root(tmp_path, monkeypatch) -> None:
    """A loose plan's leg record lands under the scratch root, keyed by plan_id alone: isolate it per test."""
    from coordinator_core import temp_layout

    monkeypatch.setattr(temp_layout, "scratch_root", lambda *_a, **_k: tmp_path / "scratch-root")


def _git(root: Path, *args: str, date: str = "") -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
    }
    if date:
        env["GIT_COMMITTER_DATE"] = date
    return git_setup.run(
        ["git", *args], cwd=root, env=env, capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout.strip()


def _repo(tmp_path: Path, date: str = "") -> "tuple[Path, str]":
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "plan.md").write_text(f"---\nplan_id: {PLAN_ID}\n---\n\n# p\n", encoding="utf-8")
    _git(root, "add", "plan.md")
    _git(root, "commit", "-q", "-m", "base", date=date)
    return root, _git(root, "rev-parse", "HEAD")


def _record(root: Path, status: str, **extra) -> None:
    record_tests_supersession(repo_root=root, plan_id=PLAN_ID, tests={"status": status, "run": 10, **extra})


def _call(root: Path, sha: str) -> dict:
    return leg._test_leg({"plan_path": "plan.md", "run_base_sha": sha, "repo_root": str(root), "wait": True})


def test_failing_record_requires_changes_with_failure_count(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    _record(root, "fail", failed=3)
    out = _call(root, sha)
    assert set(out) == RESULT_KEYS
    assert (out["verdict"], out["findings"], out["agent_type"]) == ("REQUIRES_CHANGES", 3, "dispatch.test_leg")
    assert out["rebuild_recommended"] is False and out["em_may_think_differently"] == []
    assert (root / out["sidecar_path"]).is_file()


def test_passing_fresh_record_is_approved(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    _record(root, "pass", failed=0)
    out = _call(root, sha)
    assert (out["verdict"], out["findings"]) == ("APPROVED", 0)


def test_a_run_manifest_json_resolves_its_plan_id(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    (root / "manifest.json").write_text('{"plan_id": "%s"}' % PLAN_ID, encoding="utf-8")
    _record(root, "fail", failed=2)
    out = leg._test_leg({"plan_path": "manifest.json", "run_base_sha": sha, "repo_root": str(root)})
    assert (out["verdict"], out["findings"]) == ("REQUIRES_CHANGES", 2)


def test_absent_record_is_a_typed_measure_refusal(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    with pytest.raises(CallerFacingValidationError, match="names no test targets"):
        _call(root, sha)


def test_record_older_than_the_run_base_is_not_fresh(tmp_path):
    root, sha = _repo(tmp_path, date="2099-01-01T00:00:00Z")
    _record(root, "fail", failed=2)
    with pytest.raises(CallerFacingValidationError, match="names no test targets"):
        _call(root, sha)


def test_errored_record_is_unmeasured_not_a_pass(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    _record(root, "errored")
    with pytest.raises(CallerFacingValidationError, match="names no test targets"):
        _call(root, sha)


@pytest.mark.parametrize(
    "params",
    [
        {},
        {"plan_path": "", "run_base_sha": "abcd1234"},
        {"plan_path": "plan.md", "run_base_sha": "not-a-sha"},
        {"plan_path": "plan.md"},
        {"plan_path": "missing.md", "run_base_sha": "abcd1234"},
    ],
)
def test_bad_params_raise_a_caller_facing_error(tmp_path, params):
    root, _ = _repo(tmp_path)
    with pytest.raises(CallerFacingValidationError):
        leg._test_leg({**params, "repo_root": str(root)})


def test_unknown_commit_raises_a_caller_facing_error(tmp_path):
    root, _ = _repo(tmp_path)
    with pytest.raises(CallerFacingValidationError):
        _call(root, "deadbeef" * 5)


def test_one_git_spawn_no_pytest_and_under_the_bar(tmp_path, monkeypatch):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    _record(root, "pass", failed=0)
    spawned: list = []
    real = subprocess.run

    def counting(argv, *a, **kw):
        spawned.append(list(argv))
        return real(argv, *a, **kw)

    monkeypatch.setattr(leg.subprocess, "run", counting)
    started = time.process_time()
    out = _call(root, sha)
    elapsed = time.process_time() - started
    assert out["verdict"] == "APPROVED"
    assert len(spawned) == 1 and spawned[0][0] == "git"
    assert not any("pytest" in part for argv in spawned for part in argv)
    assert elapsed < 0.5


def _worker_leg(root: Path, **fields) -> Path:
    run = root / "state" / "warp" / "run-1"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text('{"plan_id": "%s"}' % PLAN_ID, encoding="utf-8")
    import json as _json

    (run / "test-leg.json").write_text(_json.dumps(fields), encoding="utf-8")
    return run / "manifest.json"


def _call_manifest(root: Path, manifest: Path, sha: str) -> dict:
    return leg._test_leg({"plan_path": str(manifest), "run_base_sha": sha, "repo_root": str(root), "wait": True})


def test_worker_scoped_test_record_newer_than_base_is_approved(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _worker_leg(root, status="pass", status_after="pass", tests_run=11, tests_failed=0, failing=[],
                           measured_at="2026-12-04T02:41:04.744012+00:00")
    out = _call_manifest(root, manifest, sha)
    assert (out["verdict"], out["findings"]) == ("APPROVED", 0)
    assert "test-leg.json" in (root / out["sidecar_path"]).read_text(encoding="utf-8")


def test_worker_scoped_test_failure_requires_changes(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _worker_leg(root, status="fail", tests_run=5, tests_failed=2, failing=["a", "b"],
                           measured_at="2026-12-04T02:41:04+00:00")
    out = _call_manifest(root, manifest, sha)
    assert (out["verdict"], out["findings"]) == ("REQUIRES_CHANGES", 2)


def test_worker_record_older_than_base_or_zero_run_is_not_a_verdict(tmp_path):
    root, sha = _repo(tmp_path, date="2099-01-01T00:00:00Z")
    manifest = _worker_leg(root, status="pass", tests_run=11, failing=[], measured_at="2026-12-04T02:41:04+00:00")
    with pytest.raises(CallerFacingValidationError, match="names no test targets"):
        _call_manifest(root, manifest, sha)
    (tmp_path / "b").mkdir()
    root2, sha2 = _repo(tmp_path / "b", date="2020-01-01T00:00:00Z")
    manifest2 = _worker_leg(root2, status="pass", tests_run=0, failing=[], measured_at="2026-12-04T02:41:04+00:00")
    with pytest.raises(CallerFacingValidationError, match="names no test targets"):
        _call_manifest(root2, manifest2, sha2)


def test_a_plan_path_that_is_not_a_run_manifest_ignores_a_sibling_leg_file(tmp_path):
    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    (root / "test-leg.json").write_text(
        '{"status": "pass", "tests_run": 3, "failing": [], "measured_at": "2026-12-04T02:41:04+00:00"}',
        encoding="utf-8")
    with pytest.raises(CallerFacingValidationError, match="names no test targets"):
        _call(root, sha)


def _matched_head_manifest(root: Path, monkeypatch, result: dict) -> Path:
    import json as _json

    run = root / "state" / "warp" / "run-mh"
    run.mkdir(parents=True)
    manifest = run / "manifest.json"
    manifest.write_text(_json.dumps({"plan_id": PLAN_ID, "run_id": "run-mh", "review_declared_paths": ["prod.py"]}), encoding="utf-8")
    (root / "prod.py").write_text("x = 1\n", encoding="utf-8")
    (root / "test_prod.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    _git(root, "add", "prod.py", "test_prod.py")
    _git(root, "commit", "-q", "-m", "add")
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *_a, **_k: ["test_prod.py"])
    monkeypatch.setattr(leg, "_RUN_LEG", lambda *_a, **_k: dict(result))
    return manifest


def test_a_green_matched_head_leg_stamps_tests_ran_at_in_the_run_record_dir_and_clears_the_ledger(tmp_path, monkeypatch):
    import json as _json
    from datetime import datetime, timedelta, timezone

    from coordinator_core.ops.dispatch_emit.ledger_test_freshness import TESTS_RAN_AT_KEY, stale_tests_refusal

    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _matched_head_manifest(
        root, monkeypatch, {"status": "pass", "status_after": "pass", "tests_run": 4, "failing": [], "over_budget": False})
    aged = (datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()
    os.utime(root / "prod.py", (aged, aged))
    assert _call_manifest(root, manifest, sha)["verdict"] == "APPROVED"
    record = _json.loads((root / "state" / "warp" / "run-mh" / "test-leg.json").read_text(encoding="utf-8"))
    assert datetime.fromisoformat(record[TESTS_RAN_AT_KEY]).tzinfo is not None
    assert set(record["tested_blobs"]) == {"test_prod.py", "prod.py"}
    assert stale_tests_refusal(root, ["prod.py"], {}, "run-mh") is None


def test_a_red_matched_head_leg_writes_no_tests_ran_at(tmp_path, monkeypatch):
    import json as _json

    root, sha = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    manifest = _matched_head_manifest(
        root, monkeypatch, {"status": "fail", "status_after": "fail", "tests_run": 4, "failing": ["t"], "tests_failed": 1})
    assert _call_manifest(root, manifest, sha)["verdict"] == "REQUIRES_CHANGES"
    record = _json.loads((root / "state" / "warp" / "run-mh" / "test-leg.json").read_text(encoding="utf-8"))
    assert "tests_ran_at" not in record and "tested_blobs" not in record


_TARGET = "coordinator_core/tests/test_scoped_fixture.py"


def _plan_with_target(root: Path) -> str:
    """A committed plan whose spine writes name one test file; returns the run base sha."""
    (root / "plan.md").write_text(
        f"---\nplan_id: {PLAN_ID}\n---\n\n# p\n\n```plan-tasks\n- id: C1\n  writes:\n    - {_TARGET}\n```\n", encoding="utf-8")
    (root / _TARGET).parent.mkdir(parents=True, exist_ok=True)
    (root / _TARGET).write_text("def test_x():\n    assert True\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "targets", date="2020-01-01T00:00:00Z")
    return _git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize("dirty", [False, True])
def test_no_newer_verdict_runs_the_scoped_leg_whether_or_not_the_tests_match_head(tmp_path, monkeypatch, dirty):
    root, _ = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    sha = _plan_with_target(root)
    if dirty:
        (root / _TARGET).write_text("def test_x():\n    assert False\n", encoding="utf-8")
    ran: list = []

    def measure(r, plan_file, targets):
        ran.append(list(targets))
        return {"status": "pass", "status_after": "pass", "tests_run": 4, "tests_failed": 0, "failing": []}

    monkeypatch.setattr(leg, "_RUN_LEG", measure)
    out = _call(root, sha)
    assert ran == [[_TARGET]] and (out["verdict"], out["findings"]) == ("APPROVED", 0)
    assert not (root / "test-leg.json").exists()


def test_a_failing_measured_leg_requires_changes_and_a_zero_test_leg_is_not_a_pass(tmp_path, monkeypatch):
    root, _ = _repo(tmp_path, date="2020-01-01T00:00:00Z")
    sha = _plan_with_target(root)
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: {"status": "fail", "tests_run": 5, "tests_failed": 2, "failing": ["a", "b"]})
    out = _call(root, sha)
    assert (out["verdict"], out["findings"]) == ("REQUIRES_CHANGES", 2)
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: {"status": "pass", "tests_run": 0})
    from coordinator_core import temp_layout

    monkeypatch.setattr(temp_layout, "scratch_root", lambda *_a, **_k: tmp_path / "second-scratch-root")
    with pytest.raises(CallerFacingValidationError) as err:
        _call(root, sha)
    assert "no verdict" not in str(err.value) and "measured no test" in str(err.value)
