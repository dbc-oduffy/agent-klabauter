"""``plan_tree_eviction`` resolves co-tenant ownership once per landing and stays inside the 500ms process-time
bar of the ``land_run_halt._land.integrity`` leg over a large halted index."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import co_tenant_owner, halted_withheld_index as idx
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.halted_record_eviction import EVICTED_PARKED, plan_tree_eviction

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

REC = "state/warp/run-x"
BAR_S = 0.5
OWN_COUNT = 120
HALTED_COUNT = 1500
PEER_HELD = {"pkg/own/f3.py", "pkg/own/f7.py"}


def _own_paths() -> list:
    return [f"pkg/own/f{i}.py" for i in range(OWN_COUNT)]


def _root(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "root"
    (root / REC).mkdir(parents=True)
    (root / "pkg/own").mkdir(parents=True)
    git_setup.run(["git", "init", "-q"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "config", "core.autocrlf", "false"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for p in _own_paths():
        (root / p).write_text("VALUE = 0\n", encoding="utf-8")
    git_setup.run(["git", "add", "."], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    git_setup.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "seed"], cwd=root, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for p in _own_paths():
        (root / p).write_text("VALUE = 1\n", encoding="utf-8")
    for i in range(HALTED_COUNT):
        idx.add_run(root, f"ask-20261101T000000-{i:06x}", [f"other/d{i}/f.py"], declared=[f"other/d{i}/f.py", "docs/x.md"])
    idx.add_run(root, "ask-20261102T000000-aaaaaa", sorted(PEER_HELD), declared=sorted(PEER_HELD))
    return root


def _plan(root: Path):
    own = _own_paths()
    withheld = {p: "run-dirt-uncommitted" for p in own}
    ev = plan_tree_eviction(root, REC, own, set(own), own, withheld, [])
    return ev, withheld


def test_the_landing_asks_for_co_tenant_ownership_once_not_per_path(tmp_path, monkeypatch):
    root = _root(tmp_path, monkeypatch)
    batched = []
    real = co_tenant_owner.peer_hunk_runs_many

    def counting(r, paths, **kw):
        batched.append(len(list(paths)))
        return real(r, paths, **kw)

    def per_path(*_a, **_k):
        raise AssertionError("plan_tree_eviction asked one path at a time")

    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs_many", counting)
    monkeypatch.setattr(co_tenant_owner, "peer_hunk_runs", per_path)

    ev, withheld = _plan(root)

    assert batched == [OWN_COUNT]
    assert ev is not None


def test_the_batched_answer_equals_the_per_path_answer_and_the_same_paths_are_parked(tmp_path, monkeypatch):
    root = _root(tmp_path, monkeypatch)
    own = _own_paths()
    many = co_tenant_owner.peer_hunk_runs_many(root, own, exclude_run_id="run-x")
    for p in own:
        assert many[p] == co_tenant_owner.peer_hunk_runs(root, p, exclude_run_id="run-x"), p
    assert {p for p, runs in many.items() if runs} == PEER_HELD

    ev, withheld = _plan(root)

    assert ev is not None
    assert set(ev.evicted) == set(own) - PEER_HELD
    assert all(withheld[p] == EVICTED_PARKED for p in ev.evicted)
    assert all(withheld[p] != EVICTED_PARKED for p in PEER_HELD)


def test_the_integrity_leg_stays_under_the_500ms_process_time_bar(tmp_path, monkeypatch):
    root = _root(tmp_path, monkeypatch)
    start = time.process_time()
    ev, _withheld = _plan(root)
    elapsed = time.process_time() - start
    assert ev is not None
    assert elapsed < BAR_S, elapsed
