"""The emit's preblitz anchor scan runs under a step deadline: a scan that blocks parks the emit as
a determinate not-started reply naming the step, mints no run, and a re-send proceeds."""

from __future__ import annotations

import shutil
import subprocess
import threading
import time

import pytest

from coordinator_core.ops import _anchor_check
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit import ask_compose, land_deadline, op
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_ledger_seed import REL, _put, repo  # noqa: F401

PLAN_REL = "docs/plans/2026-11-14-preblitz-fixture.md"
PLAN = """---
anchor_premises:
  - id: AP1
    claim: the fixture file holds one needle
    check:
      command: grep -c needle fixture.txt
      expect: "1"
---
# plan
"""


@pytest.fixture
def planned(repo, monkeypatch):  # noqa: F811
    _put(repo)
    sizing = repo / REL
    text = sizing.read_text(encoding="utf-8").replace("tshirt: XS", "tshirt: M").replace("route: dispatch", "route: plan")
    sizing.write_text(text, encoding="utf-8", newline="\n")
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / PLAN_REL).write_text(PLAN, encoding="utf-8", newline="\n")
    (repo / "fixture.txt").write_text("needle\n", encoding="utf-8")
    shutil.rmtree(repo / ".git")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.invalid", "-C", str(repo)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    git_setup.run([*git, "init", "-q"], check=True, creationflags=flags)
    git_setup.run([*git, "add", "fixture.txt"], check=True, creationflags=flags)
    git_setup.run([*git, "commit", "-q", "-m", "fixture"], check=True, creationflags=flags)
    monkeypatch.setattr(ask_compose, "_static_plan_rel", lambda root, sizing: PLAN_REL)
    return repo


def _blocking_in_preblitz(release, real):
    """`_count_lines` that blocks only on the preblitz step's thread; earlier anchor scans run through."""

    def count(*a, **k):
        if threading.current_thread().name == "preblitz-anchor":
            release.wait(30)
        return real(*a, **k)

    return count


def _run_dirs(root):
    base = root / RECORD_DIR_ROOT
    return sorted(p.name for p in base.iterdir() if p.is_dir()) if base.is_dir() else []


@pytest.mark.deliberate_wall_clock(reason="parking inside the step deadline while a scan blocks is the behaviour under test")
def test_a_blocked_count_lines_parks_the_emit_not_started_naming_the_step(planned, monkeypatch):
    release = threading.Event()
    real = _anchor_check._count_lines
    monkeypatch.setattr(_anchor_check, "_count_lines", _blocking_in_preblitz(release, real))
    monkeypatch.setattr(ask_compose, "PREBLITZ_STEP_SECS", 0.3)
    try:
        started = time.monotonic()
        reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=planned)
        spent = time.monotonic() - started
    finally:
        release.set()
    assert reply.get("status") == "not-started", {k: str(v)[:300] for k, v in reply.items()}
    assert reply["parked"] is True
    assert reply["step"] == ask_compose.PREBLITZ_STEP
    assert ask_compose.PREBLITZ_STEP in reply["error"]
    assert spent < 5.0
    assert _run_dirs(planned) == []


def test_a_resend_after_the_park_mints_one_run(planned, monkeypatch):
    release = threading.Event()
    real = _anchor_check._count_lines
    monkeypatch.setattr(_anchor_check, "_count_lines", _blocking_in_preblitz(release, real))
    monkeypatch.setattr(ask_compose, "PREBLITZ_STEP_SECS", 0.3)
    try:
        parked = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=planned)
    finally:
        release.set()
    assert parked["status"] == "not-started"
    monkeypatch.setattr(_anchor_check, "_count_lines", real)
    monkeypatch.setattr(ask_compose, "PREBLITZ_STEP_SECS", 5.0)

    reply = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=planned)

    assert reply.get("status") != "not-started" and reply["run_id"]
    assert _run_dirs(planned) == [reply["run_id"]]


def test_a_scan_inside_its_deadline_is_unchanged(planned):
    assert ask_compose.preblitz_anchor_lines(str(planned), PLAN_REL) == []
    assert land_deadline.step_remaining() is None


def test_the_step_cap_is_below_the_warm_dispatch_timeout():
    from coordinator_core import ipc

    assert ask_compose.PREBLITZ_STEP_SECS < ipc._timeout_for("dispatch.emit")


def test_the_scan_spends_one_git_spawn_and_no_worker_thread_read_with_unchanged_lines(planned, monkeypatch):
    import json

    from coordinator_core.git import run as git_run
    from coordinator_core.ops.dispatch_emit import ask_contract, halt_resume_record

    plan = planned / PLAN_REL
    plan.write_text(
        PLAN.replace("anchor_premises:", "sizing_object: " + REL + "\nanchor_premises:").replace('expect: "1"', 'expect: "2"'),
        encoding="utf-8", newline="\n",
    )
    warp = planned / ask_contract.RECORD_DIR_ROOT
    for i in range(1, 25):
        other = warp / f"ask-20261001T0000{i:02d}-aaaaaa"
        other.mkdir(parents=True)
        (other / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/2026-10-01-other.yaml"}))
    spawns = []
    real_git = git_run.run_git
    monkeypatch.setattr(git_run, "run_git", lambda *a, **k: spawns.append(a[0]) or real_git(*a, **k))

    with monkeypatch.context() as scoped:
        scoped.setattr(ask_contract, "read_json_object_direct", ask_contract._read_json_object)
        before = ask_compose._preblitz_anchor_lines(str(planned), PLAN_REL)
    spawns.clear()

    def poisoned(*a, **k):
        raise AssertionError("a worker-thread bounded read ran")

    monkeypatch.setattr(halt_resume_record, "bounded_read", poisoned)
    after = ask_compose._preblitz_anchor_lines(str(planned), PLAN_REL)

    assert after == before and len(after) == 1 and after[0].startswith("CONTRADICTED")
    assert [s[2] for s in spawns] == ["cat-file"]
