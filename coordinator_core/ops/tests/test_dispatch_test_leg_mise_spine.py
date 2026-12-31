"""A mise run's minted spine names itself by `run_id`, not `plan_id`; dispatch.test_leg and test_verdict.record both read that identity."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ipc import CallerFacingValidationError
from coordinator_core.testing import git_setup
from coordinator_core.ops import dispatch_test_leg as leg
from coordinator_core.ops import verdict_record_op
from coordinator_core.ops.dispatch_emit.verdict_supersession import record_tests_supersession
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN_ID = "20261209T192147-be557d60"
SPINE_REL = f"state/mise-inventory/{RUN_ID}.spine.md"
SPINE = f"---\nrun_id: {RUN_ID}\nderived_from: mise inventory record\n---\n\n# Minted dispatch spine\n\n## Tasks\n"


def _repo(tmp_path: Path) -> "tuple[Path, str]":
    root = tmp_path / "repo"
    (root / "state" / "mise-inventory").mkdir(parents=True)
    (root / SPINE_REL).write_text(SPINE, encoding="utf-8")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t", "GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z"}

    def git(*a):
        return git_setup.run(["git", *a], cwd=root, env=env, capture_output=True, text=True, check=True,
                              **no_console_creationflags()).stdout.strip()

    git("init", "-q")
    git("add", ".")
    git("commit", "-q", "-m", "base")
    return root, git("rev-parse", "HEAD")


def _call(root: Path, sha: str) -> dict:
    return leg._test_leg({"plan_path": SPINE_REL, "run_base_sha": sha, "repo_root": str(root)})


def test_spine_run_id_joins_the_recorded_verdict(tmp_path):
    root, sha = _repo(tmp_path)
    record_tests_supersession(repo_root=root, plan_id=RUN_ID, tests={"status": "pass", "run": 4})
    out = _call(root, sha)
    assert (out["verdict"], out["findings"]) == ("APPROVED", 0)


def test_spine_without_a_record_refuses_on_the_missing_measurement_not_the_missing_id(tmp_path):
    root, sha = _repo(tmp_path)
    with pytest.raises(CallerFacingValidationError) as exc:
        _call(root, sha)
    assert "the plan names no test targets to measure" in str(exc.value) and "carries no plan_id" not in str(exc.value)


def test_a_file_with_neither_plan_id_nor_run_id_still_refuses(tmp_path):
    root, sha = _repo(tmp_path)
    (root / SPINE_REL).write_text("---\ntitle: x\n---\n", encoding="utf-8")
    with pytest.raises(CallerFacingValidationError, match="carries no plan_id"):
        _call(root, sha)


def test_test_verdict_record_binds_a_spine_run_to_its_run_id(tmp_path):
    root, _ = _repo(tmp_path)
    assert verdict_record_op._plan_id(root, SPINE_REL) == RUN_ID
