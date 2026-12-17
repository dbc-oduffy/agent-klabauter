"""A leg that completed no test is red ("no test ran"), never `pre_existing`; a red is attributed to a peer only from a log that completed a test and a recorded run write set."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit.tests.test_ask_run_product_commit import _git, _write
from coordinator_core.ops.dispatch_emit.tests.test_land_run_clean_overlay_verify import (
    READER,
    _isolated_system_temp,  # noqa: F401
    _repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete, pytest.mark.cadence]

_ID = f"{READER}::test_reads_data"


def _commit(root, msg):
    _git(root, "add", "-A")
    _git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", msg)
    return _git(root, "rev-parse", "HEAD").strip()


def test_a_collection_failure_that_a_peer_attribution_covers_is_red_not_pre_existing(tmp_path, monkeypatch):
    root, _init = _repo(tmp_path)
    _write(root, READER, "def test_reads_data(:\n    pass\n")
    base = _commit(root, "base: reader does not collect")
    _write(root, READER, "def test_reads_data(:\n    assert True\n")
    cand = _commit(root, "candidate: reader still does not collect")
    monkeypatch.setattr(cov, "_peer_attributed_reds", lambda *a, **k: frozenset({_ID}))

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


def test_a_leg_that_completed_a_test_and_is_attributed_to_a_peer_is_pre_existing(tmp_path, monkeypatch):
    root, _init = _repo(tmp_path, data="broken\n")
    base = _git(root, "rev-parse", "HEAD").strip()
    _write(root, "t/other.txt", "x\n")
    cand = _commit(root, "candidate")
    monkeypatch.setattr(cov, "_peer_attributed_reds", lambda *a, **k: frozenset({_ID}))

    out = cov.verify(root, "run1", cand, [READER], base_sha=base)

    assert out.verdict == "pre_existing", out


def test_a_red_with_no_recorded_run_write_set_is_attributed_to_nobody(tmp_path):
    output = f"FAILED {_ID} - boom\n==== 1 failed in 0.10s ====\n"

    assert cov._peer_attributed_reds(tmp_path, "run1", output, tmp_path) == frozenset()
    assert cov._peer_attributed_reds(tmp_path, "", output, tmp_path) == frozenset()
