"""land_run_halt's halted_record_message commit changes only the run's record dir and named record files;
a finished chunk's landed code write goes in the separate "halted: land the verified code writes" commit."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import land_run_halt
from coordinator_core.ops.dispatch_emit.halt_record_pathspec import run_record_pathspec
from coordinator_core.ops.dispatch_emit.run_artifacts import outcome_rel
from coordinator_core.ops.dispatch_emit.tests.test_halt_owed_proof_lands_code import (  # noqa: F401
    PLAN,
    DONE_PY,
    GREEN,
    REC,
    RUN,
    _git,
    _stage_run,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import records_only_halt

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]


def _names(root, sha: str) -> list:
    return _git(root, "show", "--name-only", "--format=", sha).split()


def test_a_landed_code_write_leaves_the_record_commit_and_lands_in_its_own_commit(repo):
    params = _stage_run(repo, extra_code_row=False, run_outcome=GREEN)

    out = land_run_halt.land(repo, repo, params)

    assert out["committed"] is True, out
    record_sha = out["halt_commit"]["sha"]
    allowed = run_record_pathspec(RUN, REC, [outcome_rel(RUN), PLAN])
    record_names = _names(repo, record_sha)
    assert record_names and all(allowed.allows(n) for n in record_names), record_names
    assert DONE_PY not in record_names
    assert "record halted" in _git(repo, "log", "-1", "--format=%s", record_sha)
    assert out["sha"] != record_sha
    assert _names(repo, out["sha"]) == [DONE_PY]
    assert _git(repo, "log", "-1", "--format=%s", out["sha"]).startswith("halted: land the verified code writes of ")
    assert out["committed_product"] is True


def test_a_parked_code_write_stays_dirty_and_the_only_commit_is_the_record(repo):
    params = _stage_run(repo, extra_code_row=True, run_outcome=GREEN)

    out = land_run_halt.land(repo, repo, params)

    names = _names(repo, records_only_halt(out, DONE_PY))
    allowed = run_record_pathspec(RUN, REC, [outcome_rel(RUN), PLAN])
    assert names and all(allowed.allows(n) for n in names), names
    assert DONE_PY in out["withheld"]
    assert (repo / DONE_PY).read_text(encoding="utf-8") == "VALUE = 1\n"
    assert _git(repo, "show", f"HEAD:{DONE_PY}") == "VALUE = 0\n"
