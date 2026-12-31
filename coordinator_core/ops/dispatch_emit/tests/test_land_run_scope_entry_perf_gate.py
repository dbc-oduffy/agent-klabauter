"""dispatch.land_run's `land_deadline.scope_entry` leg stays under the DR-344 bar with only declared spawns,
and the prefix stages of `_land_inner` are named legs, so their cost never hides in scope_entry."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from coordinator_core.benchmarks.land_run_scope_entry_profile import SCOPE_ENTRY_BAR_MS
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import land_deadline, land_run
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

RUN = "ask-20261030T000000-abcdef"
REPO_ROOT = Path(__file__).resolve().parents[4]


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    git_setup.run(["git", "init", "-q"], cwd=str(tmp_path), check=True, **no_console_creationflags())
    monkeypatch.setattr("coordinator_core.lifecycle.main_worktree_root", lambda repo_root: tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _lock_namespace(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    locks = tmp_path_factory.mktemp("locks")
    monkeypatch.setattr("coordinator_core.locked_write._machine_lock_dir", lambda: locks)


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> list:
    """The leg ledger as it stood when `_dispatch_mode` ended, the scope still open."""
    seen: list = []
    real = land_run._dispatch_mode

    def spy(*args, **kwargs):
        try:
            return real(*args, **kwargs)
        finally:
            seen.extend(land_deadline.leg_costs())

    monkeypatch.setattr(land_run, "_dispatch_mode", spy)
    return seen


def _entry(legs: list) -> dict:
    return next(c for c in legs if c["leg"] == land_deadline.SCOPE_LEG)


PREFIX_LEGS = frozenset({
    land_deadline.SCOPE_LEG, "land_run.dispatch", "land_run.imports", "land_run.reclose", "land_run.params", "land_run.halted_route",
    "land_run.halted_commit", "land_run.validate", "land_run.token", "land_run.script_locate",
})


def _assert_scope_entry_within_gate(legs: list) -> None:
    entry = _entry(legs)
    assert entry["process_time_ms"] + entry["child_cpu_ms"] < SCOPE_ENTRY_BAR_MS
    assert entry["spawns"] <= len(land_run.SCOPE_ENTRY_SPAWNS)
    prefix = [c for c in legs if c["leg"] in PREFIX_LEGS]
    assert sum(c["process_time_ms"] + c["child_cpu_ms"] for c in prefix) < SCOPE_ENTRY_BAR_MS
    assert sum(c["spawns"] for c in prefix) <= len(land_run.SCOPE_ENTRY_SPAWNS)


def test_product_landing_prefix_is_named_legs_and_scope_entry_is_within_the_bar(repo, ledger) -> None:
    reply = land_run._handler({"run_id": RUN, "script_path": "run.mjs", "incomplete_chunks": []}, repo / ".git")

    assert reply.get("committed") is not True
    names = [c["leg"] for c in ledger]
    assert names[0] == land_deadline.SCOPE_LEG
    assert names[1:5] == ["land_run.dispatch", "land_run.imports", "land_run.reclose", "land_run.params"]
    assert "land_run.script_locate" in names
    _assert_scope_entry_within_gate(ledger)


def test_halted_record_commit_names_its_prefix_legs_so_none_hides_in_the_preceding_leg(
    repo, ledger, monkeypatch: pytest.MonkeyPatch
) -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit, halted_run_route

    halted = {"halted": "ledger-check", "reason": "stub"}
    monkeypatch.setattr(halted_run_route, "land_only_commit_route", lambda root, run_id: halted)

    def commit(root, repo_root, params):
        assert land_deadline.leg_costs()[-1]["leg"] == "land_run.halted_commit"
        assert params[halted_record_commit.HALTED_RECORD_PARAM] == halted
        return {"committed": False, "error": "fixture halted record"}

    monkeypatch.setattr(halted_record_commit, "commit_halted_record", commit)

    reply = land_run._handler({"run_id": RUN}, repo / ".git")

    assert reply["error"] == "fixture halted record"
    names = [c["leg"] for c in ledger]
    assert names[-2:] == ["land_run.halted_route", "land_run.halted_commit"]
    _assert_scope_entry_within_gate(ledger)


_COLD_PROBE = """
import json, sys
from pathlib import Path
from coordinator_core.ops.dispatch_emit import land_deadline, land_run
from coordinator_core.telemetry import spawn_counter

seen = []
real = land_run._dispatch_mode
warm = land_run._warm_land_imports
warm_cost = {}


def measure_warmup():
    token = spawn_counter.bind_scope()
    cpu = land_deadline._cpu()
    child_cpu = land_deadline._child_cpu()
    try:
        warm()
    finally:
        warm_cost.update(
            process_time_ms=(land_deadline._cpu() - cpu) * 1000,
            child_cpu_ms=(land_deadline._child_cpu() - child_cpu) * 1000,
            spawns=spawn_counter.scope_spawns(),
        )
        spawn_counter.reset_scope(token)


def spy(*args, **kwargs):
    try:
        return real(*args, **kwargs)
    finally:
        seen.extend(land_deadline.leg_costs())


land_run._dispatch_mode = spy
land_run._warm_land_imports = measure_warmup
land_run._handler({"run_id": sys.argv[2], "script_path": "run.mjs", "incomplete_chunks": []}, Path(sys.argv[1]) / ".git")
print(json.dumps({"legs": seen, "warmup": warm_cost}))
"""


def test_a_cold_first_landing_keeps_scope_entry_under_the_bar(repo, tmp_path_factory: pytest.TempPathFactory) -> None:
    import json
    import os
    import sys

    home = tmp_path_factory.mktemp("settings-home")
    env = {**os.environ, "CLAUDE_HOME": str(home), "COORDINATOR_SETTINGS_HOME": str(home / ".agent-coordinator-settings")}
    done = subprocess.run(
        [sys.executable, "-c", _COLD_PROBE, str(repo), RUN],
        capture_output=True, text=True, cwd=REPO_ROOT, env=env, check=True, **no_console_creationflags(),
    )
    probe = json.loads(done.stdout.strip().splitlines()[-1])
    legs = probe["legs"]
    assert legs[0]["leg"] == land_deadline.SCOPE_LEG
    _assert_scope_entry_within_gate(legs)
    warmup = probe["warmup"]
    prefix = [leg for leg in legs if leg["leg"] in PREFIX_LEGS]
    assert sum(leg["process_time_ms"] + leg["child_cpu_ms"] for leg in [warmup, *prefix]) < 500.0
    assert warmup["spawns"] == 0


def test_default_landing_checks_its_budget_before_dispatch_setup(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    checked: list[str] = []
    check = land_deadline.check
    dispatch_mode = land_run._dispatch_mode

    def record_check(leg: str) -> None:
        check(leg)
        checked.append(leg)

    def dispatch(*args, **kwargs):
        assert checked == ["land_run.dispatch"]
        return dispatch_mode(*args, **kwargs)

    monkeypatch.setattr(land_deadline, "check", record_check)
    monkeypatch.setattr(land_run, "_dispatch_mode", dispatch)
    land_run._handler({"run_id": RUN, "script_path": "run.mjs", "incomplete_chunks": []}, repo / ".git")
    assert checked[0] == "land_run.dispatch"


def test_product_landings_warm_their_imports_before_the_land_scope_opens(repo, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list = []
    monkeypatch.setattr(land_run, "_warm_land_imports", lambda: order.append("warm"))
    real_scope = land_deadline.scope

    def scope(*args, **kwargs):
        order.append("scope")
        return real_scope(*args, **kwargs)

    monkeypatch.setattr(land_deadline, "scope", scope)
    land_run._dispatch({"run_id": RUN, "script_path": "run.mjs", "incomplete_chunks": []}, repo)
    assert order[:2] == ["warm", "scope"]

    order.clear()
    monkeypatch.setattr(land_run, "_dispatch_halted_bounded", lambda *a, **k: {"committed": False})
    land_run._dispatch_admitted("halted", repo, repo, {"run_id": RUN}, None)
    assert "warm" not in order


def test_an_unlisted_spawn_in_scope_entry_fails_the_gate() -> None:
    import sys

    with land_deadline.scope(budget_secs=None):
        subprocess.run([sys.executable, "-c", "pass"], check=True, **no_console_creationflags())
        legs = land_deadline.leg_costs()
    assert _entry(legs)["spawns"] == 1
    with pytest.raises(AssertionError):
        _assert_scope_entry_within_gate(legs)


def test_scope_entry_above_the_cpu_bar_fails_the_gate() -> None:
    legs = [{
        "leg": land_deadline.SCOPE_LEG,
        "process_time_ms": SCOPE_ENTRY_BAR_MS + 1.0,
        "child_cpu_ms": 0.0,
        "spawns": 0,
    }]
    with pytest.raises(AssertionError):
        _assert_scope_entry_within_gate(legs)
