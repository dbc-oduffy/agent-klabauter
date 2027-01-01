"""A spool after-queue wait and a co-tenant test-leg wait that need each other break through ask_stage."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ask_spool import held
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_stage, co_tenant_cycle, stage_wait

D8 = "ask-20261203T100000-d8bdde"
C94 = "ask-20261203T101000-94c20e"
D8_SIZING = "state/sizings/d8.yaml"
C94_SIZING = "state/sizings/c94.yaml"


def _git(root: Path, *args: str) -> None:
    git_setup.run(["git", "-C", str(root), *args], check=True, capture_output=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "seed")
    return root


def _run_json(root: Path, run_id: str, sizing_rel: str) -> None:
    run_dir = root / "state" / "warp" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "run.json").write_text(json.dumps({"sizing_rel": sizing_rel}), encoding="utf-8")


def _payload(sizing: str) -> dict:
    return {
        "session_id": "s1",
        "tool_use_id": "tu-" + sizing,
        "tool_name": "Workflow",
        "tool_input": {"name": "coordinator:engine-ask", "args": {"sizing": sizing}},
    }


def _d8bdde_94c20e(repo: Path) -> None:
    """d8bdde's test leg is parked behind 94c20e (stage_wait); 94c20e's refire is held in the spool behind d8bdde."""
    _run_json(repo, D8, D8_SIZING)
    _run_json(repo, C94, C94_SIZING)
    stage_wait.park(repo, D8, [C94], ["coordinator_core/ops/dispatch_emit/tests/_receipt_check_fake.py"])
    held.hold(repo, _payload(C94_SIZING), [{"kind": "run_end", "ref": D8}], session_id="s1")


def test_spool_held_run_is_a_need_edge(repo) -> None:
    _d8bdde_94c20e(repo)
    assert co_tenant_cycle.needs(repo, C94) == (D8,)


def test_cycle_through_sees_the_spool_edge(repo) -> None:
    _d8bdde_94c20e(repo)
    assert co_tenant_cycle.cycle_through(repo, D8, C94) == (D8, C94)


def test_break_wait_cycles_refuses_naming_both_runs_and_the_joint_remedy_deterministically(repo) -> None:
    _d8bdde_94c20e(repo)
    first = ask_stage._break_wait_cycles(repo, D8, [C94], None)
    second = ask_stage._break_wait_cycles(repo, D8, [C94], None)
    assert first == second
    refs, refusal = first
    assert refs == [C94]
    assert refusal is not None and refusal.startswith(co_tenant_cycle.CAUSE_CYCLE)
    assert D8 in refusal and C94 in refusal
    assert co_tenant_cycle.joint_remedy((D8, C94)) in refusal


def test_proceed_policy_drops_the_cyclic_ref(repo) -> None:
    _d8bdde_94c20e(repo)
    assert ask_stage._break_wait_cycles(repo, D8, [C94], {"on_blocker_dead": "proceed"}) == ([], None)


def test_a_held_entry_behind_a_third_run_forms_no_cycle(repo) -> None:
    _run_json(repo, D8, D8_SIZING)
    _run_json(repo, C94, C94_SIZING)
    held.hold(repo, _payload(C94_SIZING), [{"kind": "run_end", "ref": "ask-20261203T102000-ffffff"}], session_id="s1")
    assert co_tenant_cycle.cycle_through(repo, D8, C94) is None
    assert ask_stage._break_wait_cycles(repo, D8, [C94], None) == ([C94], None)
