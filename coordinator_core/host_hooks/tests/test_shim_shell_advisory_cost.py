"""Cost pins for the shell-command advisory path: lazy imports, one listing scope, one fire ranking,
one archive listing while unchanged, no re-read of receipts already filled from, and the answers
those cuts must keep."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from coordinator_core import warp_live
from coordinator_core.host_hooks import shim

_REPO = Path(__file__).resolve().parents[3]
_LAZY = ("coordinator_core.ops.dispatch_emit.ask_contract", "coordinator_core.ops.dispatch_emit.halted_run")


def test_a_session_holding_no_run_loads_neither_heavy_run_module(tmp_path):
    child = (
        "import json, sys\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from coordinator_core.session.engine_route_state import is_non_em_worker_payload\n"
        "answer = is_non_em_worker_payload({'session_id': sys.argv[3], 'cwd': sys.argv[2], 'env': {}})\n"
        f"print(json.dumps([answer, 'coordinator_core.warp_live' in sys.modules,"
        f" [m for m in {_LAZY!r} if m in sys.modules]]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", child, str(_REPO), str(tmp_path), str(uuid.uuid4())],
        capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [False, True, []]


@pytest.mark.parametrize(("status", "expected"), [(None, "unfired"), ("halted", "halted")])
def test_the_halted_marker_is_read_only_for_a_remembered_run(tmp_path, status, expected):
    # The fire registry a remembered run is looked up in exists only inside a repository.
    (tmp_path / ".git").mkdir()
    if status:
        run_dir = tmp_path / "state" / "warp" / "run-a"
        run_dir.mkdir(parents=True)
        (run_dir / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    child = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from coordinator_core.session import engine_route_state as ers\n"
        "phase = ers.unbound_native_route_phase(Path(sys.argv[2]), sys.argv[3], sys.argv[4] or None)\n"
        "print(json.dumps([str(phase), 'coordinator_core.ops.dispatch_emit.halted_run' in sys.modules]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", child, str(_REPO), str(tmp_path), str(uuid.uuid4()), "run-a" if status else ""],
        capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [expected, bool(status)]


@pytest.mark.parametrize("held", [0, 1])
def test_launch_dirs_are_resolved_only_when_a_record_needs_judging(tmp_path, monkeypatch, held):
    resolved = []
    records = [{"run_id": "run-a"}][:held]
    monkeypatch.setattr(warp_live._run_token, "session_records", lambda root, sid: records)
    monkeypatch.setattr(warp_live, "_launch_dirs", lambda tmpdir: resolved.append(tmpdir) or [])
    monkeypatch.setattr(warp_live, "_not_live_cached", lambda *a: True)
    assert warp_live.live_run_for_session(tmp_path, "sid") is None
    assert len(resolved) == held


@pytest.mark.parametrize(
    ("status", "over", "ended"),
    [("halted", True, True), ("landed", True, True), ("superseded", True, True), ("closed", True, True),
     ("resumed", True, False), ("paused", False, False), (None, False, False)],
)
def test_the_lazily_loaded_marker_read_keeps_its_verdicts(tmp_path, status, over, ended):
    run_dir = tmp_path / "state" / "warp" / "run-a"
    run_dir.mkdir(parents=True)
    if status:
        (run_dir / "halted.json").write_text(json.dumps({"status": status}), encoding="utf-8")
    assert warp_live.run_is_over(tmp_path, "run-a") is over
    assert warp_live._holds_ended_marker(tmp_path, "run-a") is ended


def test_one_backfill_ranks_the_fires_once(tmp_path, monkeypatch):
    from coordinator_core.session import engine_route_state as ers

    agent = tmp_path / "fire-a" / "agents" / "agent-1"
    agent.mkdir(parents=True)
    (agent / "process.json").write_text(json.dumps({"native_thread_id": "thread-1"}), encoding="utf-8")
    ranked = []
    real = ers._rank_fires
    monkeypatch.setattr(ers, "_rank_fires", lambda base: ranked.append(base) or real(base))
    found = ers._worker_receipts(tmp_path, "session", "thread-1", "process.json")
    assert [p.resolve() for p in found] == [(agent / "process.json").resolve()]
    assert len(ranked) == 1


def test_one_backfill_scans_each_agent_dir_once_for_both_receipt_names(tmp_path, monkeypatch):
    from coordinator_core.session import engine_route_state as ers

    agent = tmp_path / "fire-a" / "agents" / "agent-1"
    agent.mkdir(parents=True)
    (agent / "process.json").write_text(json.dumps({"native_thread_id": "thread-1"}), encoding="utf-8")
    (agent / "attempts.json").write_text(json.dumps([{"pid": 4242}]), encoding="utf-8")
    scanned = []
    real = os.scandir
    # trap: the folder clean-up after the test scans by descriptor, so the spy ends with the block.
    with monkeypatch.context() as spied:
        spied.setattr(ers.os, "scandir", lambda p: scanned.append(Path(p)) or real(p))
        assert ers._worker_receipts(tmp_path, "session", "thread-1", "process.json")
        assert scanned.count(agent) == 1
        assert ers._worker_receipts(tmp_path, "pid", 4242, "attempts.json")


def test_one_scope_proves_each_worker_identity_once(tmp_path, monkeypatch):
    from coordinator_core.session import engine_route_state as ers

    asked = []
    monkeypatch.setattr(ers, "_prove_non_em_worker", lambda p: asked.append(p) or bool(p.get("agent_id")))
    main = {"session_id": "sid-1", "cwd": str(tmp_path), "env": {}}
    worker = {**main, "agent_id": "a1"}
    with warp_live.listing_scope():
        assert [ers.is_non_em_worker_payload(p) for p in (main, dict(main), worker, worker)] == [False, False, True, True]
        assert len(asked) == 2
        assert ers.is_non_em_worker_payload({**main, "env": {"MUSE_SESSION_ID": "p"}}) is False
    assert len(asked) == 3
    ers.is_non_em_worker_payload(main)
    ers.is_non_em_worker_payload(main)
    assert len(asked) == 5


def test_an_unbound_session_loads_no_fire_modules_for_its_route_phase(tmp_path):
    child = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from coordinator_core.session.engine_route_state import native_session_route_phase\n"
        "answer = native_session_route_phase(Path(sys.argv[2]), sys.argv[3])\n"
        "print(json.dumps([answer, [m for m in ('coordinator_core.ops.workflow_fire.fire',"
        " 'coordinator_core.ops.dispatch_emit.ask_contract') if m in sys.modules]]))\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", child, str(_REPO), str(tmp_path), str(uuid.uuid4())],
        capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert json.loads(done.stdout.strip().splitlines()[-1]) == [None, []]


def _archive_entry(archive: Path, name: str, prompt: str) -> None:
    from coordinator_core.ops import baton_pm_turns

    (archive / name).mkdir(parents=True)
    (archive / name / baton_pm_turns.PM_TURNS_FILENAME).write_text(
        json.dumps({"turn": 0, "prompt": prompt}) + "\n", encoding="utf-8")


def test_the_archive_is_listed_once_until_it_changes(tmp_path, monkeypatch):
    from coordinator_core.hooks import _em_post_fire
    from coordinator_core.ops import baton_pm_turns
    from coordinator_core.session_baton import store

    hub = tmp_path / "hub"
    archive = hub / ".archive"
    _archive_entry(archive, "sid-10-2026-12-09", "do it yourself")
    _archive_entry(archive, "sid-1-2026-12-01", "do it yourself")
    _archive_entry(archive, "sid-1-2026-12-02", "carry on")
    os.utime(archive, ns=(1, 10**18))
    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: hub / sid)
    monkeypatch.setattr(baton_pm_turns, "_ARCHIVE_NAMES", {})
    listed = []
    real = os.listdir
    monkeypatch.setattr(baton_pm_turns.os, "listdir", lambda p: listed.append(p) or real(p))
    assert baton_pm_turns.archived_log_path("sid-1").parent.name == "sid-1-2026-12-02"
    assert _em_post_fire.pm_directed_hand_work("sid-1") is False
    assert len(listed) == 1
    _archive_entry(archive, "sid-1-2026-12-03", "do it yourself")
    # An mtime ahead of the clock is never settled, so this listing must not be held.
    os.utime(archive, ns=(1, 2**62))
    assert _em_post_fire.pm_directed_hand_work("sid-1") is True
    assert len(listed) == 2
    assert baton_pm_turns.archived_log_path("sid-2") is None
    assert len(listed) == 3


def test_an_unreadable_archive_answers_none(tmp_path, monkeypatch):
    from coordinator_core.ops import baton_pm_turns
    from coordinator_core.session_baton import store

    monkeypatch.setattr(store, "baton_dir", lambda sid, cwd=None: tmp_path / "hub" / sid)
    assert baton_pm_turns.archived_log_path("sid-1") is None


def test_a_backfill_stats_no_receipt_its_listing_already_statted(tmp_path, monkeypatch):
    from coordinator_core.session import engine_route_state as ers

    agent = tmp_path / "fire-a" / "agents" / "agent-1"
    agent.mkdir(parents=True)
    (agent / "process.json").write_text(json.dumps({"native_thread_id": "thread-1"}), encoding="utf-8")
    statted = []
    real = Path.stat
    monkeypatch.setattr(Path, "stat", lambda p, *a, **k: statted.append(p.name) or real(p, *a, **k))
    assert ers._worker_receipts(tmp_path, "session", "thread-1", "process.json")
    assert "process.json" not in statted
    # Outside a `_worker_receipts` call there is no held stat, so a fresh one is taken.
    assert ers._listed_stat(agent / "process.json").st_size > 0
    assert "process.json" in statted


def test_a_later_process_reads_only_receipts_it_must(tmp_path, monkeypatch):
    from coordinator_core.session import worker_pointers as wp

    root = tmp_path / "headless"
    agent = root / "fire-a" / "agents" / "agent-1"
    agent.mkdir(parents=True)
    receipt = agent / "process.json"
    receipt.write_text(json.dumps({"native_thread_id": "thread-1"}), encoding="utf-8")

    def files(name):
        return [receipt] if name == "process.json" else []

    reads = []
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda p, *a, **k: reads.append(p.name) or real(p, *a, **k))

    def fresh_process():
        monkeypatch.setattr(wp, "_BACKFILLED", set())
        reads.clear()
        assert wp.backfill_once(root, files) is True
        return reads.count("process.json")

    assert fresh_process() == 1
    assert fresh_process() == 0
    (root / "session-thread-1").unlink()
    assert fresh_process() == 1
    assert wp.read_pointer(root, wp.KIND_SESSION, "thread-1") == agent
    receipt.write_text(json.dumps({"native_thread_id": "thread-22"}), encoding="utf-8")
    assert fresh_process() == 1
    assert wp.read_pointer(root, wp.KIND_SESSION, "thread-22") == agent


def test_a_reread_older_receipt_leaves_a_shared_key_on_the_newer_one(tmp_path, monkeypatch):
    from coordinator_core.session import worker_pointers as wp

    root = tmp_path / "headless"
    older, newer = (root / "fire-a" / "agents" / name for name in ("older", "newer"))
    for agent in (older, newer):
        agent.mkdir(parents=True)
        (agent / "process.json").write_text(json.dumps({"native_thread_id": "thread-1"}), encoding="utf-8")

    def files(name):
        return [newer / name, older / name] if name == "process.json" else []

    for touched in (False, True):
        if touched:
            os.utime(older / "process.json", ns=(1, 1))
        monkeypatch.setattr(wp, "_BACKFILLED", set())
        wp.backfill_once(root, files)
        assert wp.read_pointer(root, wp.KIND_SESSION, "thread-1") == newer


def test_a_failed_pointer_write_is_retried_by_the_next_process(tmp_path, monkeypatch):
    from coordinator_core.session import worker_pointers as wp

    root = tmp_path / "headless"
    agent = root / "fire-a" / "agents" / "agent-1"
    agent.mkdir(parents=True)
    (agent / "process.json").write_text(json.dumps({"native_thread_id": "thread-1"}), encoding="utf-8")

    def files(name):
        return [agent / name] if name == "process.json" else []

    with monkeypatch.context() as broken:
        broken.setattr(wp, "write_pointer", lambda *a: False)
        broken.setattr(wp, "_BACKFILLED", set())
        wp.backfill_once(root, files)
    monkeypatch.setattr(wp, "_BACKFILLED", set())
    wp.backfill_once(root, files)
    assert wp.read_pointer(root, wp.KIND_SESSION, "thread-1") == agent


@pytest.mark.parametrize("engine", ["slow", "down"])
def test_a_command_the_cold_path_denies_is_still_denied(tmp_path, monkeypatch, engine):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    (tmp_path / ".git").mkdir()

    def dial(request):
        if engine == "slow":
            time.sleep(1.0)
        return None

    monkeypatch.setattr(shim, "_dial", dial)
    payload = {"hook_event_name": "PreToolUse", "session_id": str(uuid.uuid4()), "cwd": str(tmp_path),
               "tool_name": "exec_command", "tool_input": {"command": "git stash clear"}}
    assert shim.decide("codex", payload)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_the_three_time_limits_are_unchanged():
    spec = importlib.util.spec_from_file_location(
        "host_guard_limits", _REPO / "coordinator" / "bin" / "unimatrix-host-guard.py")
    host_guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host_guard)
    assert (host_guard.DEFAULT_BUDGET_SECS, shim.DIAL_BUDGET_SECS, shim.LATE_VERDICT_WALL_SECS) == (0.5, 0.15, 0.30)
