"""plan.tasks.mutate ``observation-receipt`` discharges a landed-SHA observation only on a verified receipt,
and ``em-discharge`` refuses text that only claims DEFERRED/unmeasured."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import owed_leg_queue, post_commit_observation
from coordinator_core.testing import git_setup
from coordinator_core.ops.plan_tasks_mutate import _handler
from coordinator_core.ops.tests.test_plan_tasks_mutate import _make_git_repo, _seed_plan
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_PLAN = """\
---
title: "Receipt Plan"
status: ready
---

# Receipt Plan

## Tasks

```yaml plan-tasks
- id: E1
  title: EM step
  change_kind: script-edit
  surface: some/path.py
  queue_scope: project
  performer: em
  disposition: open
  body: |
    Do it.
```
"""
_OBS = "run1--C9-post-land-proof"


def _git(repo: Path, *args: str) -> str:
    return git_setup.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True, check=True, **no_console_creationflags(),
    ).stdout.strip()


@pytest.fixture
def world(tmp_path):
    repo = _make_git_repo(tmp_path)
    plan = _seed_plan(repo, "r.md", _PLAN)
    (repo / "landed.txt").write_text("landed\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "landed")
    sha = _git(repo, "rev-parse", "HEAD")
    tree = _git(repo, "rev-parse", f"{sha}^{{tree}}")
    record = {
        "id": "C9-post-land-proof", "run_id": "run1", "plan": "", "reason": "post-land-proof", "detail": "C9",
        "created": "2026-12-09T00:00:00Z", "kind": "post_land_proof", "recheck": "measure",
        "landed_sha": sha, "landed_tree": tree,
    }
    path = repo / owed_leg_queue.OWED_LEGS_DIR / f"{_OBS}.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(record, sort_keys=False), encoding="utf-8")
    return repo, plan, sha, tree


def _receipt(repo: Path, **over) -> dict:
    params = {
        "verb": "observation-receipt", "observation_id": _OBS, "command": "run the installed build",
        "output": "installed build serves landed.txt: 3 passed", "host": "mac-mini", **over,
    }
    return asyncio.run(_handler(params, repo_root=repo / ".git"))


def _still_open(repo: Path) -> bool:
    return [o.observation_id for o in post_commit_observation.open_observations(repo)] == [_OBS]


def test_stale_sha_receipt_is_refused_and_names_the_sha(world):
    repo, _plan_file, sha, tree = world
    stale = _git(repo, "rev-parse", "HEAD~1")

    out = _receipt(repo, measured_sha=stale, measured_tree=tree)

    assert out["exit_code"] == 1 and stale[:12] in out["error"] and sha[:12] in out["error"]
    assert _still_open(repo)


def test_receipt_measured_on_other_bytes_is_refused(world):
    repo, _plan_file, sha, _tree = world
    other_tree = _git(repo, "rev-parse", "HEAD~1^{tree}")

    out = _receipt(repo, measured_sha=sha, measured_tree=other_tree)

    assert out["exit_code"] == 1 and "other bytes" in out["error"]
    assert _still_open(repo)


@pytest.mark.parametrize("output", ["DEFERRED", "unmeasured, pending", "not measured yet"])
def test_deferred_only_receipt_output_is_refused(world, output):
    repo, _plan_file, sha, tree = world

    out = _receipt(repo, measured_sha=sha, measured_tree=tree, output=output)

    assert out["exit_code"] == 1 and "DEFERRED" in out["error"]
    assert _still_open(repo)


def test_missing_receipt_field_is_refused(world):
    repo, _plan_file, sha, tree = world

    out = _receipt(repo, measured_sha=sha, measured_tree=tree, command="")

    assert out["exit_code"] == 1 and "command" in out["error"]
    assert _still_open(repo)


def test_unknown_observation_is_refused(world):
    repo, _plan_file, sha, tree = world

    out = _receipt(repo, observation_id="run1--nope", measured_sha=sha, measured_tree=tree)

    assert out["exit_code"] == 1 and "no open observation" in out["error"]


def test_valid_receipt_discharges_the_observation_and_a_repeat_is_refused(world):
    repo, _plan_file, sha, tree = world

    out = _receipt(repo, measured_sha=sha, measured_tree=tree)

    assert out["exit_code"] == 0 and out["applied"] is True, out
    assert post_commit_observation.open_observations(repo) == []
    assert owed_leg_queue.open_owed_legs(repo) == []
    record = yaml.safe_load((repo / owed_leg_queue.OWED_LEGS_DIR / f"{_OBS}.yaml").read_text(encoding="utf-8"))
    assert record["status"] == "discharged" and record["receipt"]["measured_sha"] == sha and record["receipt"]["host"] == "mac-mini"
    assert _receipt(repo, measured_sha=sha, measured_tree=tree)["exit_code"] == 1


@pytest.mark.parametrize("claim", ["DEFERRED", "deferred: unmeasured", "Not measured, pending", "TBD"])
def test_em_discharge_refuses_text_that_only_claims_deferred(world, claim):
    repo, plan, _sha, _tree = world

    out = asyncio.run(_handler(
        {"verb": "em-discharge", "plan_path": str(plan), "id": "E1", "text": claim}, repo_root=repo / ".git",
    ))

    assert out["exit_code"] == 1 and "observation-receipt" in out["error"]


def test_em_discharge_refuses_deferred_only_evidence(world):
    repo, plan, _sha, _tree = world

    out = asyncio.run(_handler(
        {"verb": "em-discharge", "plan_path": str(plan), "id": "E1", "text": "ran the check", "evidence": "unmeasured"},
        repo_root=repo / ".git",
    ))

    assert out["exit_code"] == 1 and "observation-receipt" in out["error"]


def test_em_discharge_still_records_a_real_discharge(world):
    repo, plan, _sha, _tree = world

    out = asyncio.run(_handler(
        {"verb": "em-discharge", "plan_path": str(plan), "id": "E1", "text": "deferred earlier, then ran pytest: 4 passed"},
        repo_root=repo / ".git",
    ))

    assert out["exit_code"] == 0 and out["applied"] is True, out
