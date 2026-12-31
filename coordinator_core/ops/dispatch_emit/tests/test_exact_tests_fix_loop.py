"""The run's exact test list governs the fix loop: a retest, a stale-ledger rerun, a tripwire rerun and the landing
new-red gate hand the leg only listed tests, report the rest in not_run, and leave an unpinned run unchanged."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops import test_leg_run
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import (
    exact_tests, land_run, landing_retest, ledger_stale_rerun, retest_targeted, tripwire_rerun,
)
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "run-exact1"
LISTED = "pkg/test_listed.py"
OTHER = "pkg/test_other.py"
GREEN = {"status_after": "pass", "status": "pass", "tests_run": 2, "failing": [], "over_budget": False}


def _pin(root: Path, *tests: str) -> None:
    exact_tests.write_pin(root, RUN, tests)


def _break_pin(root: Path) -> None:
    path = record_dir(root, RUN) / exact_tests.PIN_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")


def _fake_run(calls: list, result: dict = GREEN):
    def run(targets, **kwargs):
        calls.append((list(targets), kwargs))
        return dict(result)

    return run


def test_narrow_to_run_pin_keeps_listed_and_names_the_rest_in_not_run(tmp_path):
    _pin(tmp_path, LISTED, f"{OTHER}::test_b")

    kept, not_run = retest_targeted.narrow_to_run_pin(
        tmp_path, RUN, [LISTED, OTHER, "pkg/test_third.py", "-q"])

    assert kept == ["-q", LISTED, f"{OTHER}::test_b"]
    assert not_run == [{"test": "pkg/test_third.py", "reason": exact_tests.SKIP_REASON}]


def test_narrow_to_run_pin_leaves_an_unpinned_run_alone(tmp_path):
    assert retest_targeted.narrow_to_run_pin(tmp_path, RUN, [LISTED, OTHER]) == ([LISTED, OTHER], [])


def test_narrow_to_run_pin_refuses_an_unreadable_pin(tmp_path):
    _break_pin(tmp_path)
    with pytest.raises(exact_tests.ExactTestsPinError):
        retest_targeted.narrow_to_run_pin(tmp_path, RUN, [LISTED])


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture(autouse=True)
def _fast_cmd(monkeypatch):
    monkeypatch.setenv("COORDINATOR_FAST_TEST_CMD", "pytest -q")


def _retest(tmp_path: Path, tests: list[str], ran: list):
    task = tmp_path / "params.json"
    task.write_text(json.dumps({"run_id": RUN}), encoding="utf-8")
    for rel in tests:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("def test_x():\n    pass\n", encoding="utf-8")
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")

    def run(argv, cwd=None, **_kw):
        ran.append(list(argv))
        return 0

    code = retest_targeted.main(
        ["--params-file", str(task), "--repo-root", str(tmp_path),
         *[x for t in tests for x in ("--tests", t)], "--detached-child"],
        run=run, dirty=lambda root: [], wait_budget_secs=None,
    )
    out = landing_retest.fresh_verdict_path(tmp_path, RUN)
    return code, json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}


def test_retest_with_nothing_in_the_list_is_an_error_naming_not_run_and_runs_no_pytest(tmp_path):
    _pin(tmp_path, LISTED)
    ran: list = []

    code, verdict = _retest(tmp_path, [OTHER], ran)

    assert code == 2 and ran == []
    assert verdict["status"] == "error" and verdict["tests_run"] == 0
    assert verdict["zero_run_cause"] == test_leg_run.ZERO_RUN_EXACT_EMPTY
    assert verdict["not_run"] == [{"test": OTHER, "reason": exact_tests.SKIP_REASON}]


def test_retest_with_an_unreadable_pin_is_an_error_never_an_ordinary_run(tmp_path):
    _break_pin(tmp_path)
    ran: list = []

    code, verdict = _retest(tmp_path, [LISTED], ran)

    assert code == 2 and ran == []
    assert verdict["status"] == "error" and verdict["zero_run_cause"] == test_leg_run.ZERO_RUN_EXACT_PIN


def test_retest_hands_pytest_only_the_listed_test_and_stamps_the_rest(tmp_path):
    _pin(tmp_path, LISTED)
    ran: list = []

    code, verdict = _retest(tmp_path, [LISTED, OTHER], ran)

    assert code == 0 and ran, (code, verdict)
    flat = [a for argv in ran for a in argv]
    assert any(LISTED in a for a in flat) and not any(OTHER in a for a in flat)
    assert verdict["tests"] == [LISTED]
    assert verdict["not_run"] == [{"test": OTHER, "reason": exact_tests.SKIP_REASON}]


def test_retest_of_an_unpinned_run_runs_every_target(tmp_path):
    ran: list = []

    code, verdict = _retest(tmp_path, [LISTED, OTHER], ran)

    assert code == 0 and verdict["tests"] == [LISTED, OTHER] and "not_run" not in verdict


def _row(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir(parents=True, exist_ok=True)
    for rel in ("pkg/mod.py", LISTED, OTHER):
        (tmp_path / rel).write_text("x = 1\n", encoding="utf-8")


def test_stale_ledger_rerun_runs_the_listed_test_with_the_run_as_exact_run(tmp_path, monkeypatch):
    _row(tmp_path)
    _pin(tmp_path, LISTED)
    calls: list = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(calls))

    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py", LISTED, OTHER])

    assert out["green"] is True
    targets, kwargs = calls[0]
    assert kwargs["exact_run"] == RUN and kwargs["touched"] == ["pkg/mod.py", LISTED]
    assert OTHER not in targets and OTHER not in kwargs["touched"]
    assert out["not_run"] == [{"test": OTHER, "reason": exact_tests.SKIP_REASON}]


def test_stale_ledger_rerun_of_an_unpinned_run_keeps_every_write(tmp_path, monkeypatch):
    _row(tmp_path)
    calls: list = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(calls))

    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, ["pkg/mod.py", LISTED, OTHER])

    assert out["green"] is True and "not_run" not in out
    assert calls[0][1]["touched"] == ["pkg/mod.py", LISTED, OTHER]


def test_stale_ledger_rerun_with_nothing_listed_is_the_not_run_refusal_and_never_a_pass(tmp_path, monkeypatch):
    _row(tmp_path)
    _pin(tmp_path, "pkg/test_elsewhere.py")
    calls: list = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(calls))

    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, [LISTED, OTHER])

    assert out["green"] is False and calls == []
    assert exact_tests.SKIP_REASON in out["detail"]
    assert {e["test"] for e in out["not_run"]} == {LISTED, OTHER}
    assert ledger_stale_rerun.wait_for_result(tmp_path, RUN, [LISTED, OTHER], timeout_s=0)["unfinished"] is True
    assert ledger_stale_rerun.rerun_deferred(tmp_path, tmp_path, RUN, [LISTED, OTHER])["green"] is False


def test_stale_ledger_rerun_with_an_unreadable_pin_runs_nothing(tmp_path, monkeypatch):
    _row(tmp_path)
    _break_pin(tmp_path)
    calls: list = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(calls))

    out = ledger_stale_rerun.rerun_stale_tests(tmp_path, tmp_path, RUN, [LISTED])

    assert out["green"] is False and calls == [] and "exact test pin" in out["detail"]


@pytest.fixture
def spawns(monkeypatch):
    calls: list = []
    monkeypatch.setattr(tripwire_rerun, "spawn_detached",
                        lambda root, script, args=None, **_kw: calls.append(list(args or [])) or True)
    return calls


def test_tripwire_rerun_launches_only_the_listed_importers(tmp_path, spawns):
    _pin(tmp_path, LISTED)
    run_dir = tmp_path / "state" / RUN

    got = tripwire_rerun.launch(tmp_path, run_dir, "abc", {"tripwires_not_run": [LISTED, OTHER]})

    assert got is not None and len(spawns) == 1
    assert LISTED in spawns[0] and OTHER not in spawns[0]


def test_tripwire_rerun_launches_nothing_when_no_importer_is_listed(tmp_path, spawns):
    _pin(tmp_path, "pkg/test_elsewhere.py")

    assert tripwire_rerun.launch(tmp_path, tmp_path / RUN, "abc", {"tripwires_not_run": [LISTED, OTHER]}) is None
    assert spawns == []


def test_tripwire_rerun_launches_nothing_for_an_unreadable_pin(tmp_path, spawns):
    _break_pin(tmp_path)

    assert tripwire_rerun.launch(tmp_path, tmp_path / RUN, "abc", {"tripwires_not_run": [LISTED]}) is None
    assert spawns == []


@pytest.fixture
def gate(monkeypatch):
    from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov

    monkeypatch.setattr(land_run, "_on_warm_request_path", lambda: False)
    monkeypatch.setattr(cov, "_commit_sha", lambda root, ref: "a" * 40)
    monkeypatch.setattr(land_run, "_tests_could_run", lambda *a, **k: True)
    monkeypatch.setattr(land_run, "_post_land_commit", lambda *a, **k: "b" * 40)


def test_new_red_gate_hands_the_leg_the_landings_run_as_exact_run(tmp_path, gate, monkeypatch):
    calls: list = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(
        calls, {**GREEN, "not_run": [{"test": OTHER, "reason": exact_tests.SKIP_REASON}]}))

    out = land_run._new_red_gate(tmp_path, ["pkg/mod.py"], [], {}, run_id=RUN)

    assert calls[0][1]["exact_run"] == RUN and calls[0][0] == []
    assert out["not_run"] == [{"test": OTHER, "reason": exact_tests.SKIP_REASON}] and out["new_red"] == []


def test_new_red_gate_without_a_run_id_is_the_unchanged_ordinary_leg(tmp_path, gate, monkeypatch):
    calls: list = []
    monkeypatch.setattr(test_leg_run, "run", _fake_run(calls))

    out = land_run._new_red_gate(tmp_path, ["pkg/mod.py"], [], {})

    assert "exact_run" not in calls[0][1] and "not_run" not in out


def test_new_red_gate_with_an_unreadable_pin_is_an_advisory_not_a_silent_pass(tmp_path, gate):
    _break_pin(tmp_path)

    out = land_run._new_red_gate(tmp_path, ["pkg/mod.py"], [], {}, run_id=RUN)

    assert out["new_red"] == [] and "exact test pin" in out["advisory"]
