"""A run holding an open post-land observation lands its checkpoint but is not flipped complete."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halted_run, land_run, owed_leg_queue, post_commit_observation, terminal_commit
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_MANIFEST_MARKER,
    RUN_DIR_ROOT,
    StageManifest,
    record_dir,
)
from coordinator_core.ops.dispatch_emit.commit_request import ChunkCommit, CommitRequest, render_marker
from coordinator_core.ops.dispatch_emit.completion_gate import JUDGE_AGENT
from coordinator_core.ops.dispatch_emit.tests._review_fixture import reviewed
from coordinator_core.ops.dispatch_emit.tests.test_engine_falsifier_at_close_e2e import finished_falsifier_jobs
from coordinator_core.win_portability import no_console_creationflags
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


@pytest.fixture(autouse=True)
def _falsifier_already_finished(monkeypatch: pytest.MonkeyPatch) -> None:
    finished_falsifier_jobs(monkeypatch)


_REVIEWED = reviewed()
_PLAN = """---
title: p
status: executing
plan_id: pln-x-123456
prime_exit_criterion:
  text: a.py exists
---

# Plan

## Tasks

```yaml plan-tasks
- id: C3
  title: t3
  change_kind: code-edit
  surface: a.py
  disposition: open
  deferred: false
```
"""
_JUDGED = {
    "status": "met", "observation": "a.py exists at HEAD", "sidecar": "j.md",
    "authored_by": JUDGE_AGENT, "falsifier": {"verdict": "pass", "output": "ls a.py\na.py"},
}
_TESTS = {"status": "pass", "run": 1, "failed": 0, "sidecar": "t.md"}


def _git(args, cwd: Path) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "docs").mkdir(parents=True)
    _git(["init", "-q"], root)
    _git(["config", "user.email", "t@example.com"], root)
    _git(["config", "user.name", "t"], root)
    (root / "docs" / "plan.md").write_text(_PLAN, encoding="utf-8")
    _git(["add", "."], root)
    _git(["commit", "-q", "-m", "plan"], root)
    return root


def _open_leg(repo: Path, **extra) -> Path:
    head = _git(["rev-parse", "HEAD"], repo)
    record = {
        "id": "C9-post-land-proof", "run_id": "run1", "plan": "docs/plan.md", "reason": "post-land-proof",
        "detail": "C9", "created": "2026-12-09T00:00:00Z", "kind": "post_land_proof", "recheck": "measure it",
        "landed_sha": head, "landed_tree": _git(["rev-parse", f"{head}^{{tree}}"], repo), **extra,
    }
    path = repo / owed_leg_queue.OWED_LEGS_DIR / "run1--C9-post-land-proof.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
    return path


_VERDICT = {"items": [
    {"id": "R1", "status": "post_commit", "post_commit_acts": ["installed_build_proof"], "evidence": "run the installed build"},
]}


def _run(repo: Path, **extra) -> dict:
    run_dir = repo / RUN_DIR_ROOT / "run1"
    run_dir.mkdir(parents=True)
    request = CommitRequest(chunks=(ChunkCommit(id="C3", title="t3", paths=("a.py",)),), plan_path="docs/plan.md")
    (run_dir / "commit-request.txt").write_text(render_marker(request) + "\n", encoding="utf-8")
    manifest = StageManifest(
        run_dir=f"{RUN_DIR_ROOT}/run1", rows=(), review_declared_paths=(),
        marker_path=f"{RUN_DIR_ROOT}/run1/commit-request.txt",
    )
    (run_dir / "manifest.json").write_text(json.dumps(manifest.to_json()), encoding="utf-8")
    (repo / "state" / "warp" / "run1").mkdir(parents=True, exist_ok=True)
    journaled_write(repo, "run1", "a.py", "a\n")
    (record_dir(repo, "run1") / "falsifier.json").write_text(json.dumps({
        "run_id": "run1", "kind": "criterion", "authored_by": "t", "expected_when_true": "exit 0",
        "how": f"`{Path(sys.executable).as_posix()} -c pass`", "observed": {"exit_code": 1},
    }), encoding="utf-8")
    (repo / "run.mjs").write_text(f"{ASK_MANIFEST_MARKER}{RUN_DIR_ROOT}/run1/manifest.json\n", encoding="utf-8")
    inline_review = {
        **_REVIEWED,
        "plan_id": "pln-x-123456", "prep_sidecar": None, "wave_sidecar_paths": [],
        "prep": {"run_base_sha": "a" * 40, "product_files": 1, "foreign_claims": [], "slice_files": ["a.py"]},
        "delivery": {"verdict": "PASS", "product_files": 1, "claims_unbacked": 0},
        "tests": _TESTS, "criterion": dict(_JUDGED),
    }
    return terminal_commit._handler(
        {"script_path": "run.mjs", "incomplete_chunks": [], "inline_review": inline_review,
         "session_id": "11111111-2222-3333-4444-555555555555", **extra},
        repo_root=repo / ".git",
    )


def test_default_landing_opens_a_sha_stamped_observation_and_blocks_completion(repo, monkeypatch):
    monkeypatch.setattr(terminal_commit, "_routes_to_land_run", lambda params: False)

    out = _run(repo, ledger_verdict=_VERDICT)

    assert out["committed"] is True and out["sha"], out
    (obs,) = post_commit_observation.open_observations(repo, "run1")
    assert obs.row_id == "R1-post-land-proof" and obs.landed_sha == out["sha"]
    assert obs.landed_tree == _git(["rev-parse", f"{out['sha']}^{{tree}}"], repo)
    assert any(b.startswith("observation open: run1--R1-post-land-proof") for b in out["completion_gate"]["blockers"])
    assert out["plan_status"] == "not-stamped"


def test_run_landing_path_opens_the_observation_through_the_same_recorder(repo, monkeypatch):
    monkeypatch.setattr(terminal_commit, "_routes_to_land_run", lambda params: True)
    calls: list = []
    real = land_run.record_post_commit_observations
    monkeypatch.setattr(land_run, "record_post_commit_observations", lambda *a, **k: calls.append(a) or real(*a, **k))

    out = _run(repo, ledger_verdict=_VERDICT)

    assert out["committed"] is True and out["sha"], out
    assert len(calls) == 1
    (obs,) = post_commit_observation.open_observations(repo, "run1")
    assert obs.row_id == "R1-post-land-proof" and obs.landed_sha == out["sha"]


def test_default_landing_whose_observation_write_fails_is_not_completed(repo, monkeypatch):
    monkeypatch.setattr(terminal_commit, "_routes_to_land_run", lambda params: False)
    monkeypatch.setattr(owed_leg_queue, "write_owed_legs", lambda *a, **k: [])

    out = _run(repo, ledger_verdict=_VERDICT)

    assert out["committed"] is True, out
    assert "observation unrecorded: R1-post-land-proof" in out["completion_gate"]["blockers"]
    assert out["plan_status"] == "not-stamped"
    assert "status: executing" in (repo / "docs" / "plan.md").read_text(encoding="utf-8")


def test_landing_without_an_installed_build_proof_item_opens_nothing(repo, monkeypatch):
    monkeypatch.setattr(terminal_commit, "_routes_to_land_run", lambda params: False)

    out = _run(repo, ledger_verdict={"items": [{"id": "R2", "status": "post_commit", "post_commit_acts": ["sha_reply"]}]})

    assert out["committed"] is True, out
    assert post_commit_observation.open_observations(repo, "run1") == []


def test_open_observation_lands_the_checkpoint_but_does_not_complete_the_run(repo):
    _open_leg(repo)

    out = _run(repo)

    assert out["committed"] is True and out["sha"], out
    assert any(b.startswith("observation open: run1--C9-post-land-proof") for b in out["completion_gate"]["blockers"])
    assert out["plan_status"] == "not-stamped"
    assert "status: executing" in (repo / "docs" / "plan.md").read_text(encoding="utf-8")
    marker = halted_run.read_strict(record_dir(repo, "run1"))
    assert marker["status"] == halted_run.STATUS_HALTED and marker["halted"] == "completion-gate"


def test_discharged_observation_does_not_block_completion(repo):
    path = _open_leg(repo)
    record = yaml.safe_load(path.read_text(encoding="utf-8"))
    record["status"] = post_commit_observation.DISCHARGED
    path.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")

    out = _run(repo)

    assert out["committed"] is True, out
    assert "completion_gate" not in out
    assert halted_run.read_strict(record_dir(repo, "run1")) is None


def test_record_post_land_proofs_stamps_the_landed_sha_and_tree(repo):
    head = _git(["rev-parse", "HEAD"], repo)

    land_run.record_post_land_proofs(repo, "run1", "docs/plan.md", [{"id": "C9", "recheck": "pytest x"}], landed_sha=head)

    (obs,) = post_commit_observation.open_observations(repo, "run1")
    assert obs.landed_sha == head and obs.landed_tree == _git(["rev-parse", f"{head}^{{tree}}"], repo)


def test_record_post_land_proofs_without_a_sha_stamps_nothing(repo):
    land_run.record_post_land_proofs(repo, "run1", "docs/plan.md", [{"id": "C9", "recheck": "pytest x"}])

    (obs,) = post_commit_observation.open_observations(repo, "run1")
    assert obs.landed_sha == "" and obs.landed_tree == ""


def test_post_commit_verdict_item_with_installed_build_proof_opens_a_stamped_observation(repo):
    head = _git(["rev-parse", "HEAD"], repo)
    verdict = {"items": [
        {"id": "R1", "status": "post_commit", "post_commit_acts": ["installed_build_proof"], "evidence": "run the installed build"},
        {"id": "R2", "status": "post_commit", "post_commit_acts": ["sha_reply"]},
    ]}

    land_run.record_post_commit_observations(repo, "run1", "docs/plan.md", verdict, head)

    (obs,) = post_commit_observation.open_observations(repo, "run1")
    assert obs.row_id == "R1-post-land-proof" and obs.landed_sha == head


def test_em_discharge_never_discharges_a_post_land_proof_leg(repo):
    head = _git(["rev-parse", "HEAD"], repo)
    land_run.record_post_land_proofs(repo, "run1", "docs/plan.md", [{"id": "C9", "recheck": "pytest x"}], landed_sha=head)
    evidence = repo / "docs" / "plan.evidence.yaml"
    evidence.write_text(yaml.safe_dump({"em_discharged": {"C9-post-land-proof": {"text": "deferred"}, "C9": {"text": "done"}}}), encoding="utf-8")

    open_ids = [r["id"] for r in owed_leg_queue.open_owed_legs(repo)]

    assert open_ids == ["C9-post-land-proof"]


def test_a_discharged_post_land_proof_leg_is_not_reopened_by_a_second_landing(repo):
    head = _git(["rev-parse", "HEAD"], repo)
    land_run.record_post_land_proofs(repo, "run1", "docs/plan.md", [{"id": "C9", "recheck": "pytest x"}], landed_sha=head)
    (obs,) = post_commit_observation.open_observations(repo, "run1")
    receipt = post_commit_observation.Receipt(
        obs.observation_id, head, obs.landed_tree, "pytest x", "1 passed", "host",
    )
    assert post_commit_observation.discharge(repo, receipt) is None
    assert owed_leg_queue.open_owed_legs(repo) == []

    land_run.record_post_land_proofs(repo, "run1", "docs/plan.md", [{"id": "C9", "recheck": "pytest x"}], landed_sha=head)

    assert owed_leg_queue.open_owed_legs(repo) == []
