"""A run whose only test write is a new untracked file reaches test collection, for pytest and vitest; a peer's untracked file does not."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import retest_targeted as rt
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import _isolated_system_temp, _repo  # noqa: F401

RUN = "runUntrackedOnly"
PY_TEST = "t/test_own_only.py"
TS_TEST = "engine/src/own-only.test.ts"
PEER_TS = "engine/src/peer-scratch.test.ts"
PEER_PY = "t/peer_scratch.py"


def _declare(root, *paths):
    manifest = cov.measured_rev_record_path(root, RUN).with_name("manifest.json")
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(json.dumps({"review_declared_paths": list(paths)}), encoding="utf-8")


def _world(tmp_path):
    """HEAD holds the base only; the worktree carries the run's own untracked pytest and vitest files and a peer's."""
    root, head = _repo(tmp_path)
    _write(root, PY_TEST, "def test_runs():\n    assert True\n")
    _write(root, TS_TEST, "// spec\n")
    _write(root, PEER_TS, "// peer spec\n")
    _write(root, PEER_PY, "PEER = True\n")
    _declare(root, PY_TEST, TS_TEST)
    return root, head


def test_the_covered_fallback_admits_the_runs_own_untracked_test_of_any_type_and_only_those(tmp_path):
    root, _head = _world(tmp_path)

    assert rt.covering_dirty_paths(root) == [PEER_PY, PY_TEST]
    paths, source = rt._run_write_set(root, {"run_id": RUN}, rt.covering_dirty_paths)

    assert source == "covering_dirty_paths"
    assert TS_TEST in paths and PY_TEST in paths
    assert PEER_TS not in paths


def test_an_undeclared_run_adds_no_untracked_file_beyond_the_py_allowance(tmp_path):
    root, _head = _world(tmp_path)

    paths, _source = rt._run_write_set(root, {"run_id": "runNobodyDeclared"}, rt.covering_dirty_paths)

    assert TS_TEST not in paths and PEER_TS not in paths


def test_pytest_runs_the_runs_only_test_when_it_is_a_new_untracked_file(tmp_path):
    root, head = _world(tmp_path)

    out = cov.verify(root, RUN, head, [PY_TEST], touched=[PY_TEST])

    assert out.verdict == "green", out
    assert "1 passed" in out.detail, out.detail


def test_vitest_runs_the_runs_only_test_when_it_is_a_new_untracked_file(tmp_path, monkeypatch):
    root, _head = _world(tmp_path)
    handed: list = []

    def fake_run(argv, targets, cwd, budget_s):
        handed.append(list(targets))
        return {"rc": 0, "stdout": " Test Files  1 passed (1)\n      Tests  3 passed (3)\n", "stderr": "", "argv": [*argv, *targets]}

    monkeypatch.setattr(tlr.jtr, "resolve_declared_runner", lambda _root: {"argv": ["pnpm", "vitest", "run"], "kind": "vitest", "declared_by": "test"})
    monkeypatch.setattr(tlr.jtr, "run", fake_run)

    result = tlr.run([TS_TEST], base_sha=None, head_sha=None, base_export_out=None, budget_s=60.0, cwd=str(root), run_id=RUN)

    assert handed == [[TS_TEST]]
    assert result["tests_run"] >= 1 and result["status"] == "pass"
