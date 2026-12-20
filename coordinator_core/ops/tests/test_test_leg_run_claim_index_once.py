"""A touched-set test leg reads the co-tenant claim index once, starts its pytest clock after mirror prep and holds a slice back for the importer phase."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.benchmarks import fixture_settings_home
from coordinator_core.benchmarks import test_leg_claim_index_budget as bench
from coordinator_core.git import call_io_scope
from coordinator_core.ops import test_leg_run as tlr
from coordinator_core.ops.dispatch_emit import clean_overlay_verify as cov
from coordinator_core.ops.dispatch_emit import co_tenant_owner, live_run_index, run_token, test_reach

ME = "ask-20261214T100000-aaaaaa"
PEER = "ask-20261214T101000-bbbbbb"
PEER_TEST = "coordinator/bin/tests/test_peer_untracked.py"


@pytest.fixture
def leg_fixture(tmp_path: Path):
    with fixture_settings_home(tmp_path):
        yield bench.build_fixture(tmp_path, 6)


def test_a_touched_set_leg_computes_the_claim_index_once(leg_fixture) -> None:
    leg = bench._one_leg(leg_fixture, 0.0, 540.0)

    assert leg["status_after"] == "pass" and len(leg["spawns"]) == 2
    assert len(leg["claim_index_ms"]) == 1


def test_run_once_opens_one_scope_around_the_leg_and_leaves_no_slices_behind(monkeypatch) -> None:
    seen: dict = {}

    def leg(targets, **kwargs):
        seen["open"] = call_io_scope.scope_open()
        tlr._LEG_SLICES[:] = [(0.0, 1.0, 1.0)]
        return {"targets": targets}

    monkeypatch.setattr(tlr, "_run_leg", leg)

    assert tlr._run_once(["t.py"], budget_s=1.0) == {"targets": ["t.py"]}
    assert seen["open"] is True
    assert call_io_scope.scope_open() is False
    assert tlr._LEG_SLICES == []


def test_a_slow_mirror_prep_leaves_the_pytest_timeout_unchanged(leg_fixture) -> None:
    quick = bench._one_leg(leg_fixture, 0.0, 540.0)
    slow = bench._one_leg(leg_fixture, 3.0, 540.0)

    assert slow["status_after"] == "pass"
    assert abs(quick["spawns"][1]["timeout"] - slow["spawns"][1]["timeout"]) <= 1
    assert slow["spawns"][1]["timeout"] <= 540 - tlr.PREP_BUDGET_S + 1


def test_the_pytest_clock_counts_from_the_end_of_prep_and_the_gate_deadline_follows_it(monkeypatch) -> None:
    now = time.monotonic()
    monkeypatch.setattr(tlr, "_LEG_SLICES", [(now + 10, 100.0, 10.0)])
    monkeypatch.setattr(tlr, "_LEG_DEADLINE", [now + 540])

    clock = tlr._pytest_clock(lambda: 999.0)

    assert 99.0 < clock() <= 100.0
    assert abs(tlr._LEG_DEADLINE[0] - (time.monotonic() + clock())) < 1.0 and tlr._LEG_DEADLINE[0] < now + 101


def test_prep_that_runs_past_its_slice_raises_the_timeout_and_no_slice_set_keeps_the_leg_clock(monkeypatch) -> None:
    monkeypatch.setattr(tlr, "_LEG_SLICES", [(time.monotonic() - 1.0, 100.0, 10.0)])
    with pytest.raises(subprocess.TimeoutExpired):
        tlr._pytest_clock(lambda: 999.0)

    monkeypatch.setattr(tlr, "_LEG_SLICES", [])
    assert tlr._pytest_clock(lambda: 999.0)() == 999.0


def test_the_first_phase_leaves_the_importer_phase_a_reserved_slice(leg_fixture) -> None:
    leg = bench._one_leg(leg_fixture, 0.0, 540.0)
    first, second = leg["spawns"]

    assert first["timeout"] is not None and second["timeout"] > 0
    pytest_slice = 540.0 - tlr.PREP_BUDGET_S
    assert abs(bench._importer_reserve_s(leg["spawns"]) - min(tlr.TRIPWIRE_BUDGET_S, pytest_slice / 4)) <= 2


def test_run_phased_holds_back_a_quarter_of_a_short_budget_and_the_second_phase_still_gets_time(monkeypatch) -> None:
    timeouts: list = []

    def fake_run(argv, cwd, timeout, *args, **kwargs):
        timeouts.append((timeout, kwargs.get("stall_s")))
        return subprocess.CompletedProcess(argv, 0, "1 passed in 0.01s\n", "")

    monkeypatch.setattr(cov, "_run", fake_run)
    monkeypatch.setattr(tlr, "_argv", lambda root, dest, basetemp, targets, named=False: ["py", "-c", "x", *targets])

    ran, overrun = tlr._run_phased(Path("."), Path("."), Path("."), ["a/test_a.py", "a/test_imp.py"], ["a/test_imp.py"], {}, lambda: 40.0)

    assert overrun is False and ran.returncode == 0
    assert timeouts[0] == (30, None)
    assert timeouts[1][0] >= 39 and timeouts[1][1] is None


def test_a_first_phase_that_times_out_propagates_to_the_leg_timeout_arm(monkeypatch) -> None:
    def fake_run(argv, cwd, timeout, *args, **kwargs):
        raise subprocess.TimeoutExpired(argv, timeout)

    monkeypatch.setattr(cov, "_run", fake_run)
    monkeypatch.setattr(tlr, "_argv", lambda root, dest, basetemp, targets, named=False: ["py", "-c", "x", *targets])

    with pytest.raises(subprocess.TimeoutExpired):
        tlr._run_phased(Path("."), Path("."), Path("."), ["a/test_a.py", "a/test_imp.py"], ["a/test_imp.py"], {}, lambda: 40.0)


def test_a_single_phase_leg_keeps_the_stall_watched_run(monkeypatch) -> None:
    calls: list = []
    monkeypatch.setattr(cov, "_run_pytest_retrying", lambda argv, dest, env: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "1 passed in 0s\n", ""))
    monkeypatch.setattr(tlr, "_argv", lambda root, dest, basetemp, targets, named=False: ["py", "-c", "x", *targets])

    tlr._run_phased(Path("."), Path("."), Path("."), ["a/test_a.py"], [], {}, lambda: 40.0)

    assert len(calls) == 1


@pytest.fixture
def peer_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(test_reach, "_tracked", lambda _root: frozenset())
    return root


def test_an_empty_claim_index_is_not_memoized_for_the_rest_of_the_scope(peer_repo, monkeypatch) -> None:
    run_token.mint(peer_repo, PEER, "s.mjs", marker=True, session_id="sess-peer")
    live_run_index.stage(peer_repo, PEER, [PEER_TEST], time.time())
    real, answers = co_tenant_owner._claim_index, [{}]
    monkeypatch.setattr(co_tenant_owner, "_claim_index", lambda root, rid: answers.pop(0) if answers else real(root, rid))

    with call_io_scope.call_io_scope():
        assert co_tenant_owner.foreign_untracked(peer_repo, ME, [PEER_TEST]) == {}
        found = co_tenant_owner.foreign_untracked(peer_repo, ME, [PEER_TEST])

    assert found[PEER_TEST]["owner"] == PEER


def test_a_populated_claim_index_is_memoized_for_the_scope_and_read_fresh_outside_one(peer_repo, monkeypatch) -> None:
    run_token.mint(peer_repo, PEER, "s.mjs", marker=True, session_id="sess-peer")
    live_run_index.stage(peer_repo, PEER, [PEER_TEST], time.time())
    real, built = co_tenant_owner._claim_index, []
    monkeypatch.setattr(co_tenant_owner, "_claim_index", lambda root, rid: built.append(rid) or real(root, rid))

    with call_io_scope.call_io_scope():
        co_tenant_owner.foreign_untracked(peer_repo, ME, [PEER_TEST])
        co_tenant_owner.foreign_untracked(peer_repo, ME, [PEER_TEST])
    assert built == [ME]

    co_tenant_owner.foreign_untracked(peer_repo, ME, [PEER_TEST])
    co_tenant_owner.foreign_untracked(peer_repo, ME, [PEER_TEST])
    assert built == [ME, ME, ME]
