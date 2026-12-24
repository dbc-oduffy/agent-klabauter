"""co_tenant_cycle: need-edge walk over real stage-wait, halt-marker and halted-index records."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import co_tenant_cycle, live_run_index, run_token, stage_wait
from coordinator_core.testing import git_setup

SHARED = "bin/agent-klabauter-doctor-probe.py"
# trap: halts older than `halted_withheld_index.stale_after_days` are ignored, so a fixed date in a run id expires.
DAY = time.strftime("%Y%m%d", time.gmtime(time.time() - 86400))
A = f"ask-{DAY}T100000-aaaaaa"
B = f"ask-{DAY}T101000-bbbbbb"
C = f"ask-{DAY}T102000-cccccc"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    return root


def _halt(repo: Path, run_id: str, withheld, cause: str = "co_tenant_wait", status: str = "halted") -> None:
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True)
    marker = {"status": status, "halted": cause, "run_artifacts": {"withheld": {p: "kept" for p in withheld}}}
    (rd / "halted.json").write_text(json.dumps(marker), encoding="utf-8")


def _live(repo: Path, run_id: str, footprint) -> None:
    run_token.mint(repo, run_id, "s.mjs", marker=True, session_id=f"sess-{run_id}")
    live_run_index.stage(repo, run_id, list(footprint), time.time())


def _halted_edge_chain(repo: Path, *, cause: str = "co_tenant_wait", status: str = "halted") -> None:
    """C (live) holds SHARED; B (live) is parked behind halted A; A withheld SHARED."""
    _halt(repo, A, (SHARED,), cause=cause, status=status)
    _live(repo, B, ("b.py",))
    _live(repo, C, (SHARED,))
    stage_wait.park(repo, B, [A], ["p.py"])


def test_two_halted_runs_sharing_a_path_hold_nothing_so_form_no_cycle(repo) -> None:
    _halt(repo, A, (SHARED, "a.py"), cause="co_tenant_dependency")
    _halt(repo, B, (SHARED, "b.py"))
    assert co_tenant_cycle.cycle_through(repo, B, A) is None
    assert co_tenant_cycle.cycle_through(repo, A, B) is None


def test_halted_run_needing_a_live_owners_path_closes_the_cycle(repo) -> None:
    _halted_edge_chain(repo)
    assert co_tenant_cycle.cycle_through(repo, C, B) == (C, B, A)


def test_live_owner_parked_behind_the_needer_closes_the_cycle(repo) -> None:
    stage_wait.park(repo, B, [A], ["p.py"])
    assert co_tenant_cycle.cycle_through(repo, A, B) == (A, B)


def test_needs_unions_the_spool_held_blockers(repo, monkeypatch) -> None:
    from coordinator_core.ask_spool import held

    stage_wait.park(repo, B, [C], ["p.py"])
    monkeypatch.setattr(held, "waiting_on", lambda root, run_id: {B: (A,), C: ("other",)}.get(run_id, ()))
    assert co_tenant_cycle.needs(repo, B) == (A, C)
    assert co_tenant_cycle.needs(repo, A) == ()


def test_three_run_cycle_through_stage_waits(repo) -> None:
    stage_wait.park(repo, B, [C], ["p.py"])
    stage_wait.park(repo, C, [A], ["q.py"])
    assert co_tenant_cycle.cycle_through(repo, A, B) == (A, B, C)


def test_chain_without_back_edge_is_none(repo) -> None:
    stage_wait.park(repo, B, [C], ["p.py"])
    assert co_tenant_cycle.cycle_through(repo, A, B) is None


def test_halted_owner_holding_no_shared_path_is_none(repo) -> None:
    _halt(repo, A, ("a.py",))
    _halt(repo, B, ("b.py",))
    assert co_tenant_cycle.cycle_through(repo, B, A) is None


def test_halted_run_with_a_non_co_tenant_cause_has_no_halted_edge(repo) -> None:
    _halted_edge_chain(repo, cause="test_infra_failure")
    assert co_tenant_cycle.cycle_through(repo, C, B) is None


def test_resumed_marker_has_no_halted_edge(repo) -> None:
    _halted_edge_chain(repo, status="resumed")
    assert co_tenant_cycle.cycle_through(repo, C, B) is None


def test_cycle_not_reaching_the_needer_terminates_as_none(repo) -> None:
    stage_wait.park(repo, B, [C], ["p.py"])
    stage_wait.park(repo, C, [B], ["q.py"])
    assert co_tenant_cycle.cycle_through(repo, A, B) is None


def test_needer_is_never_its_own_owner(repo) -> None:
    stage_wait.park(repo, A, [A], ["p.py"])
    assert co_tenant_cycle.cycle_through(repo, A, A) is None


def test_joint_remedy_is_the_land_run_call_naming_every_run() -> None:
    call = co_tenant_cycle.joint_remedy((B, A))
    assert call == f'coordinator-invoke dispatch.land_run \'{{"joint": ["{B}", "{A}"]}}\''
    assert co_tenant_cycle.CAUSE_CYCLE == "co_tenant_cycle"


def test_joint_needs_links_two_halted_runs_sharing_a_withheld_path_both_ways(repo) -> None:
    _halt(repo, A, (SHARED, "a.py"), cause="co_tenant_cycle")
    _halt(repo, B, (SHARED, "b.py"), cause="co_tenant_dependency")
    _live(repo, C, (SHARED,))
    ids = (A, B)
    assert co_tenant_cycle.joint_needs(repo, A, ids) == (B,)
    assert co_tenant_cycle.joint_needs(repo, B, ids) == (A,)
    assert co_tenant_cycle.cycle_through(repo, A, B) is None


def test_joint_needs_ignores_ids_outside_the_set_and_disjoint_paths(repo) -> None:
    _halt(repo, A, (SHARED,), cause="co_tenant_cycle")
    _halt(repo, B, (SHARED,), cause="co_tenant_dependency")
    _halt(repo, C, ("c.py",), cause="co_tenant_dependency")
    assert co_tenant_cycle.joint_needs(repo, A, (A, C)) == ()
    assert co_tenant_cycle.joint_needs(repo, C, (A, B, C)) == ()
    assert co_tenant_cycle.joint_needs(repo, A, (A, B, C)) == (B,)


def test_joint_needs_adds_no_path_edge_for_a_non_co_tenant_halt(repo) -> None:
    _halt(repo, A, (SHARED,), cause="test_infra_failure")
    _halt(repo, B, (SHARED,), cause="co_tenant_dependency")
    assert co_tenant_cycle.joint_needs(repo, A, (A, B)) == ()


def test_joint_needs_keeps_stage_wait_blockers_within_ids(repo) -> None:
    stage_wait.park(repo, A, [B, C], ["p.py"])
    assert co_tenant_cycle.joint_needs(repo, A, (A, B)) == (B,)


def test_walk_spawns_nothing(repo, monkeypatch) -> None:
    _halted_edge_chain(repo)

    def _boom(*_a, **_k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    assert co_tenant_cycle.cycle_through(repo, C, B) == (C, B, A)


def _git(root: Path, *args: str, data: bytes | None = None) -> str:
    return git_setup.run(
        ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        input=data, capture_output=True, check=True,
    ).stdout.decode().strip()


def _real_repo(repo: Path, files: dict) -> None:
    import shutil

    shutil.rmtree(repo / ".git")
    _git(repo, "init", "-q")
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text, encoding="utf-8")
        _git(repo, "add", rel)
    _git(repo, "commit", "-q", "-m", "base")


def _own_delta(repo: Path, run_id: str, rel: str, text: str) -> None:
    sha = _git(repo, "hash-object", "-w", "--stdin", data=text.encode("utf-8"))
    rd = repo / "state" / "warp" / run_id
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "withheld-own-delta.json").write_text(json.dumps({"paths": {rel: {"blob": sha}}}), encoding="utf-8")


def test_joint_needs_links_a_run_importing_a_name_another_own_delta_defines(repo, monkeypatch) -> None:
    _real_repo(repo, {"a.py": "x = 1\n", "infra.py": "OLD = 1\n"})
    _own_delta(repo, A, "a.py", "x = 1\nfrom infra import INFRA_STAGES\n")
    _own_delta(repo, B, "infra.py", "OLD = 1\nINFRA_STAGES = ('a',)\n")

    def _boom(*_a, **_k):
        raise AssertionError("spawn")

    monkeypatch.setattr(subprocess, "Popen", _boom)
    assert co_tenant_cycle.joint_needs(repo, A, (A, B)) == (B,)
    assert co_tenant_cycle.joint_needs(repo, B, (A, B)) == ()


def test_joint_needs_draws_no_edge_for_a_name_head_already_defines(repo) -> None:
    _real_repo(repo, {"a.py": "x = 1\n", "infra.py": "INFRA_STAGES = 1\n"})
    _own_delta(repo, A, "a.py", "x = 1\nfrom infra import INFRA_STAGES\n")
    _own_delta(repo, B, "infra.py", "INFRA_STAGES = 1\nOTHER = 2\n")
    assert co_tenant_cycle.joint_needs(repo, A, (A, B)) == ()


def test_joint_needs_draws_no_edge_without_own_deltas(repo) -> None:
    _real_repo(repo, {"a.py": "x = 1\n"})
    assert co_tenant_cycle.joint_needs(repo, A, (A, B)) == ()
