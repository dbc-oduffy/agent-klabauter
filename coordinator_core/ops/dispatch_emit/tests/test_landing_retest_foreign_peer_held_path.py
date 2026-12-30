"""A landing retest runs in the working tree. A red naming none of the run's landing paths is foreign and not
refused only on owner evidence: a live run holds its test file (``undeclared-dirt``, that run its
``co_tenant_owner``) or its failure text names a path a live peer holds (``peer-held-path``). A red with no owner
evidence, or naming the run's own path, stays caused and refused. Stub runner stands in for pytest; the
co-tenant and peer-claim lookups are stubbed at their seams."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, landing_retest, landing_targeted_tests, retest_head_baseline, retest_targeted, run_write_set

RUN_ID = "run-peer-held"
INV = "test_a.py::t0"
OWN = "src/own.py"
PEER = "coordinator_core/distill/launch_args.py"
UNHELD = "coordinator_core/other/nobody.py"


def _retest(tmp_path: Path, monkeypatch, *, names: list[str], held_files: frozenset = frozenset(), held_paths: frozenset = frozenset(),
) -> dict:
    """The record the retest child writes when ``INV`` is red in the working tree with a failure text naming
    ``names``; ``held_files`` are the test files a live peer run holds, ``held_paths`` the paths a live peer claims."""
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")
    root = tmp_path / "repo"
    rec = root / "state" / "warp" / RUN_ID
    rec.mkdir(parents=True)
    (rec / "manifest.json").write_text(json.dumps({"review_declared_paths": [OWN]}), encoding="utf-8")
    (root / "test_a.py").write_text("", encoding="utf-8")
    (root / OWN).parent.mkdir(parents=True)
    (root / OWN).write_text("x", encoding="utf-8")
    out = tmp_path / "task.output"
    out.write_text(json.dumps({"next_action": {"params": {"run_id": RUN_ID, "targeted_test_paths": ["test_a.py"]}}}), encoding="utf-8")

    monkeypatch.setattr(
        co_tenant_owner, "owner_of",
        lambda _root, rel, **k: {"run_id": "peer-run" if rel in held_files else None},
    )
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", lambda *a, **k: [])
    monkeypatch.setattr(
        run_write_set, "_split_peer_held",
        lambda _root, ordered, *a: ([p for p in ordered if p not in held_paths], {p: ["peer-session"] for p in ordered if p in held_paths}),
    )
    monkeypatch.setattr(retest_targeted, "_parked_waiter_paths", lambda *a: set())
    # A clean HEAD record showing every node green: without one an unowned red is unmeasured, not caused.
    monkeypatch.setattr(retest_head_baseline, "head_red_ids", lambda *a: (set(), "a" * 40, True))
    detail = "AssertionError: undispositioned writes: " + ", ".join(names)

    def _run(argv, cwd, *, log=None, timeout=None, append=False):
        cwd = Path(cwd)
        if "--collect-only" in argv:
            with open(log, "ab" if append else "wb") as sink:
                sink.write(b"test_a.py::t0\ntest_a.py::t1\n")
            return 0
        red = cwd == root
        with open(log, "ab" if append else "wb") as sink:
            if red:
                sink.write(
                    f"=== FAILURES ===\n___ t0 ___\nE   {detail}\n\n=== short test summary info ===\n"
                    f"FAILED {INV} - {detail}\n1 failed, 1 passed in 0.1s\n".encode()
                )
            else:
                sink.write(b"2 passed in 0.1s\n")
        return 1 if red else 0

    retest_targeted.main(
        ["--from-task-output", str(out), "--repo-root", str(root), "--detached-child"],
        run=_run, dirty=lambda r: [],
    )
    return json.loads(landing_retest.fresh_verdict_path(root, RUN_ID).read_text(encoding="utf-8"))


def test_a_red_in_a_test_file_a_live_run_holds_is_foreign_with_that_owner_and_not_refused(tmp_path, monkeypatch):
    record = _retest(tmp_path, monkeypatch, names=[PEER], held_files=frozenset({"test_a.py"}))

    baseline = record["baseline"]
    assert baseline["caused"] == [] and baseline["foreign"] == [INV]
    assert baseline["foreign_reason"] == {INV: landing_targeted_tests.UNDECLARED_DIRT}
    assert record[retest_targeted.CO_TENANT_OWNER_KEY] == {INV: "peer-run"}
    assert landing_targeted_tests.unevidenced_ids(baseline) == []
    assert landing_targeted_tests.failed_targeted_tests(record) == ([], "pass")


def test_a_red_naming_a_peer_held_undeclared_path_is_foreign_and_not_refused(tmp_path, monkeypatch):
    record = _retest(tmp_path, monkeypatch, names=[PEER], held_paths=frozenset({PEER}))

    baseline = record["baseline"]
    assert baseline["caused"] == [] and baseline["foreign"] == [INV]
    assert baseline["foreign_reason"] == {INV: landing_targeted_tests.PEER_HELD_PATH}
    assert landing_targeted_tests.failed_targeted_tests(record) == ([], "pass")


def test_a_red_naming_a_path_no_live_run_holds_stays_caused(tmp_path, monkeypatch):
    record = _retest(tmp_path, monkeypatch, names=[UNHELD], held_paths=frozenset({PEER}))

    assert record["baseline"]["caused"] == [INV]
    assert record[retest_targeted.CO_TENANT_OWNER_KEY] == {INV: RUN_ID}
    assert landing_targeted_tests.failed_targeted_tests(record)[1] == "failed"


def test_a_red_naming_the_runs_own_path_stays_caused_even_beside_a_peer_held_one(tmp_path, monkeypatch):
    record = _retest(tmp_path, monkeypatch, names=[OWN, PEER], held_files=frozenset({"test_a.py"}), held_paths=frozenset({PEER}))

    assert record["baseline"]["caused"] == [INV]
    assert record[retest_targeted.CO_TENANT_OWNER_KEY] == {INV: RUN_ID}
    assert landing_targeted_tests.failed_targeted_tests(record)[1] == "failed"


@pytest.mark.parametrize("held_paths", [frozenset(), frozenset({PEER})])
def test_a_red_naming_no_path_stays_caused(tmp_path, monkeypatch, held_paths):
    record = _retest(tmp_path, monkeypatch, names=["the gate is red"], held_paths=held_paths)

    assert record["baseline"]["caused"] == [INV]
    assert landing_targeted_tests.failed_targeted_tests(record)[1] == "failed"
