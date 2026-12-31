"""dispatch.land_run on a test red that the run's own later edit outran: the nodes are measured again by
the detached retest and the new record is judged; a red still current refuses as before."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import retest_targeted
from coordinator_core.ops.dispatch_emit.ask_contract import measured_rev_record_path
from coordinator_core.ops.dispatch_emit.landing_retest import fresh_verdict_path, landing_fingerprint
from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import params_path
from coordinator_core.ops.dispatch_emit.tests.test_land_run_landing_remedies import (  # noqa: F401
    RUN,
    _author,
    _declare,
    _git,
    _land,
    repo,
)
from coordinator_core.ops.dispatch_emit.tests._git_fixture import journaled_write
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

TEST_FILE = "tests/test_a.py"
NODE = f"{TEST_FILE}::test_one"
PASSING = "def test_one():\n    assert True\n"
FAILING = "def test_one():\n    assert False\n"
CARRIED = {"status": "fail", "tests_failed": 1, "tests_run": 3, "baseline": {"caused": [NODE]}}


def _setup(root, body=PASSING, measured_offset=-600, carried=CARRIED) -> dict:
    """An own edit of a committed passing test written now, and a red leg stamped ``measured_offset``
    seconds from now."""
    _author(root, "coordinator.local.md", '---\nfast_test_cmd: "python -m pytest -q"\n---\n')
    _author(root, TEST_FILE, PASSING)
    _git(["add", "coordinator.local.md", TEST_FILE], root)
    _git(["commit", "-q", "-m", "base"], root)
    journaled_write(root, RUN, TEST_FILE, body + "# edited\n")
    _author(root, TEST_FILE, body + "# edited\n")
    _declare(root, [("C1", [TEST_FILE])])
    measured = datetime.fromtimestamp(time.time() + measured_offset, timezone.utc).isoformat()
    leg = {
        "status": "fail", "status_after": "fail", "tests_run": 3, "tests_failed": 1, "failing": [NODE],
        "measured_at": measured, "head_sha": _git(["rev-parse", "HEAD"], root).strip(),
    }
    path = measured_rev_record_path(root, RUN).parent / "test-leg.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(leg), encoding="utf-8")
    extra = {"targeted_tests": carried} if carried else {}
    source = params_path(root, RUN)
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(json.dumps({"run_id": RUN, **extra}), encoding="utf-8")
    return extra


@pytest.fixture
def launched(monkeypatch):
    """The detached child's argv, captured instead of spawned."""
    calls: list = []

    def spawn(engine, script, argv, **_kwargs):
        calls.append((engine, argv))
        return True

    monkeypatch.setattr(retest_targeted, "spawn_detached", spawn)
    return calls


def _run_child(launched) -> None:
    engine, argv = launched[-1]
    env = {**os.environ, "PYTHONPATH": engine}
    subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.dispatch_emit.retest_targeted", *argv],
        cwd=engine, env=env, capture_output=True, timeout=300, **no_console_creationflags(),
    )


@pytest.mark.parametrize("carried", [CARRIED, {**CARRIED, "baseline": None}, None],
                         ids=["carried-caused", "carried-no-baseline", "leg-only"])
def test_a_stale_red_is_retested_not_refused(repo, launched, carried):
    out = _land(repo, **_setup(repo, carried=carried))

    assert out["refused"] is None and out["awaiting"]["awaiting"] == "retest", out
    assert len(launched) == 1 and NODE in launched[0][1], launched
    detail = out["integrity"][0]["detail"]
    assert "out of date" in detail and "repo-wide invariant" not in detail, detail


def test_an_inline_review_red_is_retested(repo, launched):
    _setup(repo, carried=None)
    tests = {"status": "fail", "failed": 1, "run": 3}
    out = _land(repo, inline_review={"integration_stem": "s", "slices": 1, "fixes": 0, "tests": tests})

    assert out["refused"] is None and out["awaiting"]["awaiting"] == "retest", out


def test_a_green_retest_lands(repo, launched):
    extra = _setup(repo, PASSING)
    assert _land(repo, **extra)["refused"] is None

    _run_child(launched)
    out = _land(repo, **extra)

    assert out["committed"] is True, out


def test_a_red_retest_refuses_naming_the_node_and_launches_no_other(repo, launched):
    extra = _setup(repo, FAILING)
    assert _land(repo, **extra)["refused"] is None

    _run_child(launched)
    out = _land(repo, **extra)

    assert out["refused"] == "targeted-tests-failed", out
    assert "test_one" in json.dumps(out["integrity"]), out
    assert len(launched) == 1


def test_an_edit_made_while_the_retest_runs_is_measured_again(repo, launched):
    rewrites_itself = (
        "from pathlib import Path\n\ndef test_one():\n"
        "    p = Path(__file__)\n    p.write_text(p.read_text() + '# mid-run\\n')\n    assert False\n"
    )
    extra = _setup(repo, rewrites_itself)
    assert _land(repo, **extra)["refused"] is None

    _run_child(launched)
    edited = (repo / TEST_FILE).read_text(encoding="utf-8")
    assert edited.endswith("# mid-run\n")
    (repo / TEST_FILE).write_text(edited.removesuffix("# mid-run\n"), encoding="utf-8", newline="\n")
    journaled_write(repo, RUN, TEST_FILE, edited)
    out = _land(repo, **extra)

    assert out["refused"] is None and out["awaiting"]["awaiting"] == "retest", out
    assert len(launched) == 2, launched


def _write_retest_record(root, status, **extra) -> None:
    path = fresh_verdict_path(root, RUN)
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": RUN, "status": status, "head": _git(["rev-parse", "HEAD"], root).strip(),
        "covered": landing_fingerprint(root, [TEST_FILE]), **extra,
    }
    path.write_text(json.dumps(record), encoding="utf-8")


def test_a_still_red_retest_record_with_no_baseline_refuses(repo, launched):
    extra = _setup(repo, FAILING)
    _write_retest_record(repo, "fail", failed_tests=[NODE], tests_run=1)

    out = _land(repo, **extra)

    assert out["refused"] == "targeted-tests-failed" and not launched, out
    assert "still red" in json.dumps(out["integrity"]), out


def test_a_retest_record_that_measured_nothing_does_not_keep_a_stale_red(repo, launched):
    extra = _setup(repo)
    _write_retest_record(repo, "stale")

    out = _land(repo, **extra)

    assert out["refused"] is None and len(launched) == 1, out


def test_a_red_measured_after_the_last_own_edit_refuses_at_once(repo, launched):
    out = _land(repo, **_setup(repo, measured_offset=600))

    assert out["refused"] == "targeted-tests-failed" and not launched, out


def test_a_red_of_unknown_time_refuses(repo, launched):
    other = {**CARRIED, "baseline": {"caused": ["tests/test_b.py::test_other"]}}
    out = _land(repo, **_setup(repo, carried=other))

    assert out["refused"] == "targeted-tests-failed" and not launched, out


def test_a_newer_carried_verdict_is_not_judged_by_an_older_leg(repo, launched):
    newer = {**CARRIED, "measured_at": datetime.fromtimestamp(time.time() + 600, timezone.utc).isoformat()}
    out = _land(repo, **_setup(repo, carried=newer))

    assert out["refused"] == "targeted-tests-failed" and not launched, out


def test_a_moved_head_with_no_own_edit_is_not_stale(repo, launched):
    extra = _setup(repo, measured_offset=600)
    (repo / "peer.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "peer.txt"], repo)
    _git(["commit", "-q", "-m", "peer"], repo)

    out = _land(repo, **extra)

    assert out["refused"] == "targeted-tests-failed" and not launched, out


def test_a_retest_that_cannot_launch_says_so_and_gives_the_command(repo, monkeypatch):
    monkeypatch.setattr(retest_targeted, "spawn_detached", lambda *a, **k: False)

    out = _land(repo, **_setup(repo))

    assert out["committed"] is False and out["refused"] == "targeted-tests-failed", out
    assert "the detached retest did not start" in out["error"], out
    assert "not the run's current result" in out["error"], out
    assert "--retest-targeted --params-file" in out["error"] and f"--tests {NODE}" in out["error"], out


def test_a_deleted_own_file_is_not_seen_as_an_edit(repo, launched):
    """A deletion leaves no mtime, so the recorded red stays current and refuses."""
    extra = _setup(repo, measured_offset=600)
    (repo / TEST_FILE).unlink()

    out = _land(repo, **extra)

    assert out["committed"] is False and not launched, out
