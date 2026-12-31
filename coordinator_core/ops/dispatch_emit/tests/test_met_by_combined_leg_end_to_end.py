"""A real ``test_leg_run`` leg over several nodes credits each ``met_by`` row it passed, through the ``stored-node-verdict``."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run_landed as op
from coordinator_core.ops.dispatch_emit import requirements_ledger
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_met_by_pytest_node import _no_pytest, spawned  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_halted_run_landed_met_by_wired_close import (
    _commit,
    _git,
    _init_repo,
    _write,
)
from coordinator_core.ops.dispatch_emit.tests.test_register_gate import _wb_row, _wb_sizing_text
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

RUN = "warp-2026-12-22-combined-leg-20261222T000000-abcdef"
ROWS = ("R1", "R2", "R3", "R4", "R5")
TESTS = "tests/test_a.py"
_SOURCE = '''import pytest


def test_one():
    assert True


def test_two():
    assert True


def test_fails():
    assert False


@pytest.mark.skip(reason="never runs")
def test_skipped():
    assert True


def test_unlisted():
    assert True
'''
_DROP_TWO = '''def pytest_collection_modifyitems(config, items):
    items[:] = [item for item in items if item.name != "test_two"]
'''


def seed_repo(root: Path) -> str:
    """Build a throwaway repo at *root* holding ``tests/test_a.py`` and a halt marker for ``RUN`` blocking R1-R5; returns HEAD."""
    root = Path(root)
    _init_repo(root)
    plan, sizing = "docs/plans/plan.md", "state/sizings/sizing.yaml"
    marker = f"state/warp/{RUN}/halted.json"
    _write(root, "pytest.ini", "[pytest]\n")
    _write(root, "coordinator.local.md", f'---\ntargeted_test_python: "{Path(sys.executable).as_posix()}"\n---\n')
    _write(root, TESTS, _SOURCE)
    _write(root, plan, f"---\ntitle: combined leg\nstatus: approved\nplan_id: pln-combined-leg-000001\nsizing_object: {sizing}\n"
                       f"register_claims:\n  sizing: {sizing}\n  rows: [{', '.join(ROWS)}]\n---\n\nNo spine.\n")
    _write(root, sizing, _wb_sizing_text([_wb_row(row, claimed=False, anchor="relayed") for row in ROWS]))
    _write(root, marker, json.dumps(
        {"status": "halted", "halted": "ledger-check", "plan": plan, "sizing_rel": sizing, "blocking": list(ROWS)}))
    return _commit(root, "seed", "pytest.ini", "coordinator.local.md", TESTS, plan, sizing, marker)


@pytest.fixture(autouse=True)
def _no_launch(monkeypatch):
    monkeypatch.setattr(op, "_launch", lambda root, run_id: True)
    monkeypatch.setattr(requirements_ledger, "WIRED_RERUN_BUDGET_S", 30.0)


def _leg(root: Path, sha: str, out: Path, *nodes: str) -> dict:
    subprocess.run(
        [sys.executable, "-m", "coordinator_core.ops.test_leg_run", "--head-sha", sha, "--repo-root", str(root),
         "--run-id", RUN, "--out", str(out), "--", *nodes],
        cwd=str(Path(__file__).resolve().parents[4]), capture_output=True, text=True, timeout=240,
        **no_console_creationflags(),
    )
    return json.loads(out.read_text(encoding="utf-8"))


def _land(root: Path, sha: str, *names: str) -> tuple[set, dict]:
    met_by = {row: {"sha": sha, "pytest_node": f"{TESTS}::{name}", "observed": "passed"} for row, name in zip(ROWS, names)}
    reply = op._handler({"run_id": RUN, "sha": sha, "keep_open": True, "met_by": met_by}, root)
    return set(reply.get("met_by_wired") or {}), reply.get("met_by_unwired") or {}


def test_one_leg_over_two_passing_nodes_credits_both(tmp_path, spawned):  # noqa: F811
    root = tmp_path / "repo"
    sha = seed_repo(root)
    ran = _leg(root, sha, tmp_path / "leg.json", f"{TESTS}::test_one", f"{TESTS}::test_two")
    assert ran["status"] == "pass", ran
    spawned.clear()

    wired, unwired = _land(root, sha, "test_one", "test_two", "test_unlisted")

    assert wired == {"R1", "R2"}, unwired
    assert unwired["R3"].startswith(op.PYTEST_NODE_UNMEASURED)
    _no_pytest(spawned)


def test_a_failing_leg_credits_only_the_node_that_passed(tmp_path, spawned):  # noqa: F811
    root = tmp_path / "repo"
    sha = seed_repo(root)
    ran = _leg(root, sha, tmp_path / "leg.json", f"{TESTS}::test_one", f"{TESTS}::test_fails", f"{TESTS}::test_skipped")
    assert ran["status"] == "fail", ran
    spawned.clear()

    wired, unwired = _land(root, sha, "test_one", "test_fails", "test_skipped", "test_unlisted")

    assert wired == {"R1"}, unwired
    assert unwired["R2"].startswith(op.PYTEST_NODE_FAILED)
    assert unwired["R3"].startswith(op.PYTEST_NODE_UNMEASURED) and "skipped" in unwired["R3"]
    assert unwired["R4"].startswith(op.PYTEST_NODE_UNMEASURED)
    _no_pytest(spawned)


def test_a_deselected_node_is_not_credited(tmp_path, spawned):  # noqa: F811
    root = tmp_path / "repo"
    seed_repo(root)
    _write(root, "tests/conftest.py", _DROP_TWO)
    sha = _commit(root, "drop test_two at collection", "tests/conftest.py")
    assert not _git(root, "status", "--porcelain", "--", "tests")
    _leg(root, sha, tmp_path / "leg.json", f"{TESTS}::test_one", f"{TESTS}::test_two")
    spawned.clear()

    wired, unwired = _land(root, sha, "test_one", "test_two")

    assert wired == {"R1"}, unwired
    assert unwired["R2"].startswith(op.PYTEST_NODE_UNMEASURED)
    _no_pytest(spawned)
