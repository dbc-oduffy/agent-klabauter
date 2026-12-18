"""The in-run invariant retest judges HEAD plus the run's landing paths: a peer run's dirty file that
breaks the invariant does not refuse the landing, and a run whose own path breaks it still fails."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import landing_retest
from coordinator_core.ops.dispatch_emit.tests.test_land_run_invariant_retest_in_run import (  # noqa: F401
    INV,
    RUN,
    _git,
    _land,
    owed,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_the_landing_commits_on_an_export_pass_while_a_peer_dirty_file_reds_the_live_tree(owed) -> None:
    head = _git(["rev-parse", "HEAD"], owed).strip()
    record = {
        "run_id": RUN, "head": head, "status": "pass", "tests": [INV.split("::")[0]], "tests_run": 1,
        "covered": landing_retest.landing_fingerprint(owed, ["a.py"]),
        "isolated_export": {"write_set": ["a.py"], "files": ["a.py"]},
        "export": {"status": "pass", "failed_tests": []},
        "live": {"status": "fail", "failed_tests": [INV]},
    }
    path = landing_retest.fresh_verdict_path(owed, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")

    out = _land(owed, retest_attempts=1)

    assert out["committed"] is True, out
    assert "a.py" in _git(["show", "--name-only", "--format=", "HEAD"], owed).split()
