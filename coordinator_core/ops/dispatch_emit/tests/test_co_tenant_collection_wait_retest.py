"""A co_tenant_wait halt carries the wait-for-co-tenant-then-retest remedy and is released once its owner lands."""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import (
    co_tenant_owner, halt_pauses, halted_run, halted_withheld_index, land_run, live_run_index, pause_resume, run_token,
)
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import halt_remedy_class as hrc
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.complete

PEER = "coordinator_core/ops/dispatch_emit/peer_module.py"
WAITER = "warp-2026-12-13-waiter-aaaaaa-20261213T100000-aaaaaa"
OWNER = "warp-2026-12-13-owner-bbbbbb-20261213T101000-bbbbbb"
WAITER_SIZING = "state/sizings/2026-12/waiter-aaaaaa.yaml"
OWNER_SIZING = "state/sizings/2026-12/owner-bbbbbb.yaml"


def _git(root: Path, *args: str) -> str:
    done = git_setup.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
        cwd=str(root), check=True, capture_output=True, text=True, **no_console_creationflags(),
    )
    return done.stdout.strip()


def test_co_tenant_wait_halt_maps_to_the_wait_then_retest_remedy_and_co_tenant_gone_signal() -> None:
    assert hrc.HALT_REMEDY["co_tenant_wait"] == (hrc.MECHANICAL, "wait-for-co-tenant-then-retest")
    assert hrc.CAUSE_CLEARED["co_tenant_wait"] == "co-tenant-gone"
    assert hrc.is_mechanical("co_tenant_wait")
    assert hrc.CAUSE_CLEARED["co_tenant_wait"] in pause_resume._PREDICATES


def test_a_halt_that_is_not_a_co_tenant_wait_does_not_take_the_co_tenant_signal() -> None:
    assert hrc.CAUSE_CLEARED.get("review_blocked-failing_test") != "co-tenant-gone"
    assert "review_blocked" not in hrc.CAUSE_CLEARED


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A real repo: PEER is dirty (the owner's uncommitted module) and the owner's declared a.txt is not yet committed
    past the owner's base. Returns (root, base)."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    root = tmp_path / "repo"
    (root / PEER).parent.mkdir(parents=True)
    _git(root.parent, "init", "-q", str(root))
    (root / "a.txt").write_text("a0", encoding="utf-8")
    (root / PEER).write_text("X = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "base")
    return root, _git(root, "rev-parse", "HEAD")


def _write_record(root: Path, run_id: str, name: str, doc: dict) -> None:
    rd = record_dir(root, run_id)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / name).write_text(json.dumps(doc), encoding="utf-8")


def _waiter_halted(root: Path, base: str) -> halt_pauses.Pause:
    halted_run.write_halt_marker(
        record_dir(root, WAITER), halted="co_tenant_wait", sizing_rel=WAITER_SIZING, run_base_sha=base,
        refused_paths=[{"path": PEER, "measured": "x", "landing": "y"}],
    )
    return {p.run_id: p for p in halt_pauses.open_pauses(root)}[WAITER]


def test_a_co_tenant_wait_halt_is_a_shared_path_wait_the_land_gate_recognises(world) -> None:
    root, base = world
    _waiter_halted(root, base)
    assert land_run._halted_on_shared_path(root, WAITER) is True


def test_the_waiter_stays_held_while_the_owner_is_live_and_releases_once_the_owner_work_lands(world) -> None:
    root, base = world
    run_token.mint(root, OWNER, "o.mjs", marker=True, session_id="sess-owner", sizing_rel=OWNER_SIZING)
    live_run_index.stage(root, OWNER, [PEER], time.time())
    pause = _waiter_halted(root, base)

    assert co_tenant_owner.owner_of(root, PEER, exclude_run_id=WAITER)["run_id"] == OWNER
    assert pause_resume.wait_released(root, WAITER, [PEER]) is False
    assert pause_resume.cause_cleared(root, pause) is False
    assert pause_resume.auto_resume(root, time.time()) == []

    (root / "a.txt").write_text("a1", encoding="utf-8")
    _git(root, "commit", "-q", "-am", "owner work")
    (root / PEER).write_text("X = 1\nY = 2\n", encoding="utf-8")
    halted_withheld_index.add_run(root, OWNER, ["state/warp/x/halted.json"], sizing_rel=OWNER_SIZING, declared=("a.txt", PEER), at_ns=2_000)
    _write_record(root, OWNER, "manifest.json", {"review_declared_paths": ["a.txt"], "head_sha": base})
    _write_record(root, OWNER, "halted.json", {
        "status": "halted", "sizing_rel": OWNER_SIZING, "run_artifacts": {"withheld": {"state/warp/x/halted.json": "kept"}},
    })
    owner_dir = record_dir(root, OWNER)
    (owner_dir / "run-stage.json").write_text(json.dumps({"stage": "halted"}), encoding="utf-8")

    run_token.consume(root, OWNER)
    live_run_index.release(root, OWNER)

    assert co_tenant_owner.work_landed_at_head(root, OWNER) is True
    assert co_tenant_owner.owner_of(root, PEER, exclude_run_id=WAITER)["run_id"] is None
    assert pause_resume.wait_released(root, WAITER, [PEER]) is True
    assert pause_resume.cause_cleared(root, pause) is True
    assert pause_resume.auto_resume(root, time.time()) == [WAITER]


def test_the_waiter_stays_held_when_the_owner_work_has_not_landed(world) -> None:
    root, base = world
    run_token.mint(root, OWNER, "o.mjs", marker=True, session_id="sess-owner", sizing_rel=OWNER_SIZING)
    live_run_index.stage(root, OWNER, [PEER], time.time())
    pause = _waiter_halted(root, base)
    _write_record(root, OWNER, "manifest.json", {"review_declared_paths": ["a.txt"], "head_sha": base})

    assert co_tenant_owner.work_landed_at_head(root, OWNER) is False
    assert pause_resume.cause_cleared(root, pause) is False
