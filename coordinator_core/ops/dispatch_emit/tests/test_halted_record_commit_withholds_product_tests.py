"""A halt-record commit never stages a coordinator_core/ test or benchmark, whichever branch appended it."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import halted_record_commit as hrc
from coordinator_core.ops.dispatch_emit import run_artifacts
from coordinator_core.ops.dispatch_emit.tests.test_terminal_commit_halted_record import (  # noqa: F401
    RUN,
    _call,
    _git,
    _landed,
    _write_record,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST_PATH = "coordinator_core/ops/workflow_fire/tests/test_lineage_owner_handoff.py"
BENCH_PATH = "coordinator_core/benchmarks/staged_not_landed_halt_replay.py"


def _dirty_core_files(root) -> None:
    for rel in (TEST_PATH, BENCH_PATH):
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("from coordinator_core.missing import callee\n", encoding="utf-8")


def test_a_record_set_member_under_coordinator_core_is_withheld_not_landed(repo, monkeypatch):
    _write_record(repo, RUN)
    _dirty_core_files(repo)
    real = hrc._record_set_owed

    def owed(worktree_root, run_id, plan, taken, withheld):
        paths, blobs, reply = real(worktree_root, run_id, plan, taken, withheld)
        return [*paths, TEST_PATH, BENCH_PATH.replace("/", "\\")], blobs, reply

    monkeypatch.setattr(hrc, "_record_set_owed", owed)

    out = _call(repo)

    assert out["committed"] is True, out
    names = set(_landed(repo, out, "--name-only"))
    assert names and all(hrc.is_halt_record_path(n) for n in names), names
    assert TEST_PATH not in names and BENCH_PATH not in names
    assert out["withheld"][TEST_PATH] == hrc.HALT_PRODUCT_REASON, out["withheld"]
    assert (repo / TEST_PATH).is_file() and (repo / BENCH_PATH).is_file()
    assert "state/warp/" + RUN + "/ask.md" not in out["withheld"]


def test_a_reason_line_that_is_a_substring_is_replaced_in_place():
    msg = "subject\n\nHalted-By: x\nHalt-Reason: old\nPlan: p"
    out = hrc._swap_reason_line(msg, "Halt-Reason: old", "Halt-Reason: new")
    assert out == "subject\n\nHalted-By: x\nHalt-Reason: new\nPlan: p"


def test_a_reason_line_that_is_not_a_substring_is_never_left_stale():
    msg = "subject\n\nHalted-By: x\nHalt-Reason: stale text\nPlan: p"
    out = hrc._swap_reason_line(msg, "Halt-Reason: something else", "Halt-Reason: new")
    assert "stale text" not in out
    assert out.count("Halt-Reason:") == 1 and out.endswith("Halt-Reason: new")
    bare = hrc._swap_reason_line("subject", "Halt-Reason: gone", "Halt-Reason: new")
    assert bare.splitlines()[-1] == "Halt-Reason: new"


def test_a_late_artifact_write_under_coordinator_core_is_not_relanded(repo, monkeypatch):
    _write_record(repo, RUN)
    _dirty_core_files(repo)
    record_rel = f"state/warp/{RUN}/ask.md"
    fresh = run_artifacts.RunArtifacts(
        run_id=RUN, by_class={"docs-stage": (TEST_PATH, BENCH_PATH, record_rel)}, root=repo,
    )
    land = SimpleNamespace(
        present=[TEST_PATH, BENCH_PATH.replace("/", "\\"), record_rel], deleted=[], withheld={}, ignored_excluded=[],
    )
    monkeypatch.setattr(run_artifacts, "candidate_paths", lambda *a, **k: fresh)
    monkeypatch.setattr(run_artifacts, "superseded_runs", lambda *a, **k: ())
    monkeypatch.setattr(run_artifacts, "landable", lambda *a, **k: land)
    monkeypatch.setattr(run_artifacts, "exclude_run_state", lambda value: value)
    monkeypatch.setattr(hrc.process_artifact_policy, "withhold_process_artifacts", lambda root, art: (art, {}))
    seen: list = []

    def commit(root, repo_root, params):
        seen.append(list(params["paths"]))
        return {"sha": "x"}

    monkeypatch.setattr(hrc, "_commit_v2_retrying_ref_cas", commit)
    withheld: dict = {}

    _fresh, _still, relanded = hrc._reland_late_writes(
        repo, repo / ".git", {}, RUN, f"state/warp/{RUN}", {}, None, None, withheld, {},
    )

    assert seen == [[record_rel]], seen
    assert relanded == [record_rel]
    assert withheld[TEST_PATH] == hrc.HALT_PRODUCT_REASON
    assert withheld[BENCH_PATH.replace("/", "\\")] == hrc.HALT_PRODUCT_REASON
    assert _git(["diff", "--cached", "--name-only"], repo) == ""
