"""A leg that completed no test is red ("no test ran"), never `pre_existing`; a baseline rerun excuses a failure only when it completed a test."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    READER,
    _isolated_system_temp,  # noqa: F401
    _repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]


def _commit(root, msg):
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return _git(root, "rev-parse", "HEAD").strip()


def test_a_collection_failure_that_also_fails_at_base_is_red_not_pre_existing(tmp_path):
    root, _init = _repo(tmp_path)
    _write(root, READER, "def test_reads_data(:\n    pass\n")
    base = _commit(root, "base: reader does not collect")
    _write(root, READER, "def test_reads_data(:\n    assert True\n")
    cand = _commit(root, "candidate: reader still does not collect")

    out = cov.verify(root, "run1", cand, [READER], base_sha=base)

    assert out.verdict == "red", out
    assert "no test ran" in out.detail


def test_a_zero_test_exit_5_is_never_pre_existing_green_or_a_counted_environment_defect(tmp_path):
    root, _init = _repo(tmp_path)
    _write(root, "t/test_none.py", "def helper():\n    return 1\n")
    base = _commit(root, "base")
    _write(root, "t/other.txt", "x\n")
    cand = _commit(root, "candidate")

    out = cov.verify(root, "run1", cand, ["t/test_none.py"], base_sha=base)

    assert out.verdict == "inconclusive" and out.cause == "zero_tests", out
    assert out.verdict not in ("pre_existing", "green", cov.ENV_DEFECT)


def test_a_leg_that_completed_a_test_and_fails_at_base_is_still_pre_existing(tmp_path):
    root, _init = _repo(tmp_path, data="broken\n")
    base = _git(root, "rev-parse", "HEAD").strip()
    _write(root, "t/other.txt", "x\n")
    cand = _commit(root, "candidate")

    out = cov.verify(root, "run1", cand, [READER], base_sha=base)

    assert out.verdict == "pre_existing", out


def test_a_base_rerun_that_completed_no_test_excuses_nothing(tmp_path, monkeypatch):
    ids = (f"{READER}::test_reads_data",)
    zero = subprocess.CompletedProcess(
        [], 2, f"FAILED {ids[0]} - boom\n==== 1 error in 0.10s ====\n", "",
    )
    monkeypatch.setattr(cov, "_advance", lambda *a, **k: 0)
    monkeypatch.setattr(cov, "_mirror_closure", lambda *a, **k: None)
    monkeypatch.setattr(cov, "_run", lambda *a, **k: zero)

    assert cov._base_failing_body(tmp_path, tmp_path, tmp_path, "run1", "b" * 40, ids, None) == frozenset()


def test_a_base_rerun_that_completed_the_same_failing_test_excuses_it(tmp_path, monkeypatch):
    ids = (f"{READER}::test_reads_data",)
    ran = subprocess.CompletedProcess(
        [], 1, f"FAILED {ids[0]} - boom\n==== 1 failed in 0.10s ====\n", "",
    )
    monkeypatch.setattr(cov, "_advance", lambda *a, **k: 0)
    monkeypatch.setattr(cov, "_mirror_closure", lambda *a, **k: None)
    monkeypatch.setattr(cov, "_run", lambda *a, **k: ran)

    assert cov._base_failing_body(tmp_path, tmp_path, tmp_path, "run1", "b" * 40, ids, None) == frozenset(ids)
