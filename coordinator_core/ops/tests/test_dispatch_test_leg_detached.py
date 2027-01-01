"""dispatch.test_leg replies a receipt and spawns the measuring job detached; a re-call judges its record."""
from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops import dispatch_test_leg as leg
from coordinator_core.ops import test_leg_job as job
from coordinator_core.ops import test_leg_remote

PLAN_ID = "pln-detached-000001"
SHA = "a" * 40
TARGET = "pkg/tests/test_x.py"
GREEN = {"status": "pass", "status_after": "pass", "tests_run": 3, "tests_failed": 0, "failing": []}


@pytest.fixture
def world(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    run = root / "scratch" / "warp" / "run-d1"
    run.mkdir(parents=True)
    manifest = run / "manifest.json"
    manifest.write_text(json.dumps({"plan_id": PLAN_ID, "run_id": "run-d1", "declared_test_targets": [TARGET]}), encoding="utf-8")
    monkeypatch.setattr(leg, "_committed_at", lambda r, s: datetime(2020, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(leg, "latest_tests_record", lambda *a, **k: None)
    spawned: list = []

    def spawn(argv, jdir):
        spawned.append((argv, jdir))
        return 4242

    monkeypatch.setattr(test_leg_remote, "_spawn_detached", spawn)
    return root, manifest, spawned


def _call(root: Path, manifest: Path, **extra) -> dict:
    return leg._test_leg({"plan_path": str(manifest), "run_base_sha": SHA, "repo_root": str(root), **extra})


def test_no_verdict_spawns_the_job_and_replies_the_receipt(world):
    root, manifest, spawned = world
    out = _call(root, manifest)
    assert out["status"] == "test-leg-started" and out["agent_type"] == "dispatch.test_leg"
    assert out["job_id"] == job.job_id(PLAN_ID, SHA)
    assert Path(out["receipt_path"]) == manifest.parent / job.RECEIPT_FILE
    argv, jdir = spawned[0]
    assert argv[1:4] == ["-P", "-m", "coordinator_core.ops.test_leg_job"] and argv[-3:] == [str(root), str(manifest), SHA]
    assert jdir == manifest.parent
    receipt = job.read_receipt(manifest, root)
    assert receipt["state"] == "started" and receipt["pid"] == 4242 and receipt["targets"] == [TARGET]


def test_a_live_receipt_replies_running_and_spawns_nothing(world, monkeypatch):
    root, manifest, spawned = world
    job.write_receipt(manifest, root, job.new_receipt(job.job_id(PLAN_ID, SHA), os.getpid(), manifest, SHA, [TARGET], "running"))
    monkeypatch.setattr(test_leg_remote, "_alive", lambda pid: True)
    out = _call(root, manifest)
    assert out["status"] == "test-leg-running" and spawned == []


def test_two_calls_at_once_start_one_job(world, monkeypatch):
    root, manifest, spawned = world
    both_in = threading.Barrier(2)
    monkeypatch.setattr(test_leg_remote, "_alive", lambda pid: True)

    def slow_spawn(argv, jdir):
        spawned.append((argv, jdir))
        time.sleep(0.2)
        return 4242

    monkeypatch.setattr(test_leg_remote, "_spawn_detached", slow_spawn)

    def call(_):
        both_in.wait(timeout=10)
        return leg._detached_reply(manifest, root, PLAN_ID, SHA, [TARGET])

    with ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(call, range(2)))
    assert sorted(r["status"] for r in replies) == ["test-leg-running", "test-leg-started"]
    assert len(spawned) == 1 and len({r["job_id"] for r in replies}) == 1


def test_a_dead_or_ended_receipt_respawns(world, monkeypatch):
    root, manifest, spawned = world
    monkeypatch.setattr(test_leg_remote, "_alive", lambda pid: False)
    job.write_receipt(manifest, root, job.new_receipt(job.job_id(PLAN_ID, SHA), 99, manifest, SHA, [TARGET], "running"))
    assert _call(root, manifest)["status"] == "test-leg-started"
    ended = {**job.new_receipt(job.job_id(PLAN_ID, SHA), 99, manifest, SHA, [TARGET]), "state": "failed", "ended_at": "t"}
    job.write_receipt(manifest, root, ended)
    assert _call(root, manifest)["status"] == "test-leg-started" and len(spawned) == 2


def test_the_job_records_the_leg_and_a_recall_judges_it(world, monkeypatch):
    root, manifest, spawned = world
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: dict(GREEN))
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *a, **k: [TARGET])
    assert job.main([str(root), str(manifest), SHA]) == 0
    receipt = job.read_receipt(manifest, root)
    assert receipt["state"] == "done" and receipt["verdict"] == "pass" and receipt["ended_at"]
    out = _call(root, manifest)
    assert out["verdict"] == "APPROVED" and spawned == []


def test_a_failing_job_leaves_a_failed_receipt_and_never_raises(world, monkeypatch):
    root, manifest, _ = world

    def boom(r, p, t):
        raise RuntimeError("leg exploded")

    monkeypatch.setattr(leg, "_RUN_LEG", boom)
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *a, **k: [TARGET])
    assert job.main([str(root), str(manifest), SHA]) == 1
    receipt = job.read_receipt(manifest, root)
    assert receipt["state"] == "failed" and "leg exploded" in receipt["verdict"]


def test_a_zero_test_leg_fails_the_receipt_and_records_nothing(world, monkeypatch):
    root, manifest, _ = world
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: {"status": "pass", "tests_run": 0})
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *a, **k: [TARGET])
    assert job.main([str(root), str(manifest), SHA]) == 1
    assert job.read_receipt(manifest, root)["state"] == "failed"
    assert not (manifest.parent / "test-leg.json").exists()


def test_wait_true_and_a_non_manifest_plan_keep_the_synchronous_path(world, monkeypatch):
    root, manifest, spawned = world
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: dict(GREEN))
    out = _call(root, manifest, wait=True)
    assert out["verdict"] == "APPROVED" and spawned == []


@pytest.fixture
def loose(tmp_path, monkeypatch):
    from coordinator_core import temp_layout

    root = tmp_path / "repo"
    root.mkdir()
    plan = root / "plan.md"
    plan.write_text(f"---\nplan_id: {PLAN_ID}\n---\n\n# p\n", encoding="utf-8")
    scratch = tmp_path / "scratch-root"
    monkeypatch.setattr(temp_layout, "scratch_root", lambda *_a, **_k: scratch)
    monkeypatch.setattr(leg, "_committed_at", lambda r, s: datetime(2020, 1, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(leg, "latest_tests_record", lambda *a, **k: None)
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *a, **k: [TARGET])
    spawned: list = []
    monkeypatch.setattr(test_leg_remote, "_spawn_detached", lambda argv, jdir: spawned.append((argv, jdir)) or 4343)

    def inline(*_a, **_k):
        raise AssertionError("the warm request ran the leg inline")

    monkeypatch.setattr(leg, "_RUN_LEG", inline)
    return root, plan, scratch, spawned


def test_a_non_manifest_plan_replies_started_with_no_inline_leg_and_a_receipt_under_the_scratch_root(loose):
    root, plan, scratch, spawned = loose
    out = leg._test_leg({"plan_path": str(plan), "run_base_sha": SHA, "repo_root": str(root)})
    assert out["status"] == "test-leg-started" and len(spawned) == 1
    receipt_path = Path(out["receipt_path"])
    assert scratch in receipt_path.parents and receipt_path.name == job.RECEIPT_FILE
    assert receipt_path.is_file() and job.read_receipt(plan, root)["pid"] == 4343
    assert spawned[0][1] == receipt_path.parent


def test_a_non_manifest_legs_verdict_survives_an_engine_restart(loose, monkeypatch):
    root, plan, scratch, spawned = loose
    leg._test_leg({"plan_path": str(plan), "run_base_sha": SHA, "repo_root": str(root)})
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: dict(GREEN))
    assert job.main([str(root), str(plan), SHA]) == 0
    # A restarted engine holds no in-memory state: it answers from the receipt and record on disk alone.
    assert job.durable_outcome(plan, root) == {"state": "done", "verdict": "pass", "job_id": job.job_id(PLAN_ID, SHA)}
    monkeypatch.setattr(leg, "_RUN_LEG", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("re-measured")))
    out = leg._test_leg({"plan_path": str(plan), "run_base_sha": SHA, "repo_root": str(root)})
    assert out["verdict"] == "APPROVED" and len(spawned) == 1


def test_wait_true_still_measures_a_non_manifest_plan_synchronously(loose, monkeypatch):
    root, plan, scratch, spawned = loose
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: dict(GREEN))
    out = leg._test_leg({"plan_path": str(plan), "run_base_sha": SHA, "repo_root": str(root), "wait": True})
    assert out["verdict"] == "APPROVED" and spawned == []


@pytest.mark.parametrize("wait", [False, True], ids=["detached", "wait"])
def test_a_non_manifest_plan_on_an_empty_scratch_root_marks_the_test_leg_folder_standing(loose, monkeypatch, wait):
    from coordinator_core import owner_mark, run_scratch

    root, plan, scratch, _spawned = loose
    monkeypatch.setenv(run_scratch.SCRATCH_PIN_ENV, str(scratch))
    monkeypatch.setenv(run_scratch.BUILD_PIN_ENV, str(scratch.parent / "build-root"))
    monkeypatch.setenv(run_scratch.env_name("paths.durable_root"), str(scratch.parent / "durable-root"))
    if wait:
        monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: dict(GREEN))
        # The synchronous path writes no receipt, so its record write is what creates the folder.
        monkeypatch.setattr(job, "write_receipt", lambda *a, **k: [])

    leg._test_leg({"plan_path": str(plan), "run_base_sha": SHA, "repo_root": str(root), "wait": wait})

    mark = owner_mark.read_mark(scratch / "test-leg")
    assert mark is not None and mark["owner_kind"] == "engine" and mark["process_bound"] is False


def _ended_receipt(root, manifest, state="done"):
    ended = {**job.new_receipt(job.job_id(PLAN_ID, SHA), 99, manifest, SHA, [TARGET]), "state": state, "verdict": "pass", "ended_at": "t"}
    job.write_receipt(manifest, root, ended)


def test_a_receipt_that_ended_after_the_first_read_is_judged_from_its_journal_without_measuring(world, monkeypatch):
    root, manifest, spawned = world
    _ended_receipt(root, manifest)
    ran: list = []
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: ran.append(t) or dict(GREEN))
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *a, **k: [TARGET])
    calls: list = []

    def late_record(plan_file, root_, newer):
        calls.append(1)
        if len(calls) == 1:
            return None
        return {"tests": leg._leg_tests(GREEN), "record_path": "test-leg.json", "recorded_at": "t"}

    monkeypatch.setattr(leg, "_worker_leg_record", late_record)
    out = _call(root, manifest, wait=True)
    assert out["verdict"] == "APPROVED" and ran == [] and spawned == [] and len(calls) == 2


def test_a_done_journal_with_no_readable_record_refuses_as_unmeasured_never_as_a_pass(world, monkeypatch):
    root, manifest, _ = world
    _ended_receipt(root, manifest)
    ran: list = []
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: ran.append(t) or dict(GREEN))
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *a, **k: [TARGET])
    monkeypatch.setattr(leg, "_worker_leg_record", lambda *a, **k: None)
    with pytest.raises(leg.CallerFacingValidationError) as err:
        _call(root, manifest, wait=True)
    assert "measured no pass or fail" in str(err.value) and "journaled" not in str(err.value) and ran == []


def test_a_failed_journal_falls_through_to_measuring(world, monkeypatch):
    root, manifest, _ = world
    _ended_receipt(root, manifest, state="failed")
    monkeypatch.setattr(leg, "_RUN_LEG", lambda r, p, t: dict(GREEN))
    monkeypatch.setattr(leg, "_plan_test_targets", lambda *a, **k: [TARGET])
    assert _call(root, manifest, wait=True)["verdict"] == "APPROVED"
