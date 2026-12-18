"""dispatch.land_run on a run whose test leg went stale only because an unrelated commit moved HEAD: the
retest it awaited is judged on the run's footprint, so the re-land reads that verdict, launches no
second retest, and the awaiting reply names a concrete poll source."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from coordinator_core.ops.dispatch_emit import landing_integrity as li
from coordinator_core.ops.dispatch_emit import landing_retest
from coordinator_core.ops.dispatch_emit.tests.test_land_run_landing_remedies import (  # noqa: F401
    RUN,
    _author,
    _declare,
    _git,
    _land,
    _write,
    repo,
)

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST_FILE = "tests/test_a.py"
NODE = f"{TEST_FILE}::test_one"
CARRIED = {"status": "fail", "tests_run": 1, "tests_failed": 1, "baseline": {"pre_existing": [NODE], "caused": []}}


@pytest.fixture
def run(repo, monkeypatch):
    _author(repo, "a.py", "a = 1\n")
    _declare(repo, [("C1", ["a.py"])])
    launches: list = []

    def fake_launch(root, run_id, source, nodes):
        launches.append(list(nodes))
        _record(root, "running")
        return True

    monkeypatch.setattr(li, "_retest_input", lambda root, params, run_id: ("--params-file", "params.json"))
    monkeypatch.setattr(li, "_launch_retest", fake_launch)
    return repo, launches


def _record(root, status):
    record = {
        "run_id": RUN, "head": _git(["rev-parse", "HEAD"], root).strip(), "status": status,
        "tests": [TEST_FILE], "covered": landing_retest.landing_fingerprint(root, ["a.py"]),
    }
    if status == "running":
        record["deadline"] = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    else:
        record.update(tests_run=1, tests_failed=0)
    path = landing_retest.fresh_verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def _move_head_unrelated(root):
    _write(root, "elsewhere/unrelated.txt", "sibling artifact\n")
    _git(["add", "elsewhere/unrelated.txt"], root)
    _git(["commit", "-q", "-m", "unrelated head move"], root)


def test_the_first_landing_awaits_with_a_concrete_poll_source(run):
    run, launches = run
    out = _land(run, targeted_tests=CARRIED)

    assert out["committed"] is False and out["awaiting"]["awaiting"] == "retest", out
    assert len(launches) == 1
    assert "with the run's task-output file" not in out["error"], out["error"]
    assert "with the run's task-output file" not in out["awaiting"]["poll"], out["awaiting"]


def test_an_unrelated_head_move_after_the_awaited_retest_passes_lands_without_a_second_retest(run):
    run, launches = run
    _land(run, targeted_tests=CARRIED)
    _record(run, "pass")
    _move_head_unrelated(run)

    out = _land(run, targeted_tests=CARRIED)

    assert len(launches) == 1, f"a second retest launched on the moved HEAD: {launches}"
    assert out["committed"] is True and out.get("awaiting") is None, out


def test_a_head_move_that_touched_the_footprint_still_does_not_reuse_the_verdict(run):
    run, launches = run
    _land(run, targeted_tests=CARRIED)
    _record(run, "pass")
    _write(run, "a.py", "a = 2\n")

    assert landing_retest.fresh_targeted_verdict(run, RUN) is None
