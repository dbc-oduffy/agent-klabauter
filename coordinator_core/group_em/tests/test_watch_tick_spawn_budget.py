"""A watch wake starts no more processes than pinned, and no new `sleep` wait loop appears in `coordinator/`."""

from __future__ import annotations

import ast
import io
import os
import re
import subprocess
import threading
from collections import Counter
from pathlib import Path

import pytest

from coordinator_core.group_em import capacity_record, nomination, proc_storm, watch

PROCESS_LOAD_STOP_FOR = {"polling-watches-and-waiters": "test_one_extra_start_in_a_tick_turns_the_check_red"}

_ROOT = Path(__file__).resolve().parents[3]

#: Processes one wake starts over an empty box.
_TICK_STARTS = 0
_UNTIL_EVENT_STARTS = 0


@pytest.fixture
def starts(tmp_path, monkeypatch):
    """Every `Popen` of one wake, refused and recorded; the wake reads nothing of the real box."""
    for name in ("COORDINATOR_SETTINGS_HOME", "CLAUDE_CONFIG_DIR", "CLAUDE_HOME", "HOME", "USERPROFILE",
                 "MACHINE_LOCAL_REGISTRY_DIR"):
        home = tmp_path / name.lower()
        home.mkdir()
        monkeypatch.setenv(name, str(home))
    monkeypatch.setattr(watch, "_memory_floor_mb", lambda: None)
    monkeypatch.setattr(watch, "_process_census", lambda: None)
    monkeypatch.setattr(watch, "_reap_orphans", lambda: [])
    monkeypatch.setattr(watch, "_goal_board_flags", lambda now: None)
    # The hourly process-load check is held by its own unit budget.
    monkeypatch.setattr(watch, "_process_load_is_windows", lambda: False)
    monkeypatch.setattr(watch.read_pass, "box_wide_sessions", lambda: None)
    monkeypatch.setattr(watch.read_pass, "fetch_live_agents", lambda *a, **k: [])
    monkeypatch.setattr(watch.read_pass, "read_remote_snapshot", lambda directory=None: {})
    monkeypatch.setattr(watch.remote_roster, "publish_due", lambda *a, **k: False)
    monkeypatch.setattr(proc_storm, "sample", lambda *a, **k: None)
    monkeypatch.setattr(capacity_record, "saturated_boxes", lambda *a, **k: [])
    monkeypatch.setattr(nomination, "who_fleet", lambda *a, **k: None)
    recorded: list = []

    def refuse(self, args, *a, **k):
        recorded.append(args)
        raise OSError("process start refused")

    monkeypatch.setattr(subprocess.Popen, "__init__", refuse)
    return recorded


def _wake(form: str, root: Path) -> None:
    before = set(threading.enumerate())
    stream = io.StringIO()
    if form == "tick_once":
        watch.tick_once(str(root), caller_session_id="c", group_em_session_id="g", stream=stream)
    else:
        watch.until_event(str(root), caller_session_id="c", group_em_session_id="g", stream=stream,
                          sleep_fn=lambda _s: None, max_iterations=1)
    for thread in set(threading.enumerate()) - before:
        thread.join(20)
        assert not thread.is_alive(), thread.name


def _assert_starts(recorded: list, pinned: int) -> None:
    assert len(recorded) == pinned, f"a wake started {len(recorded)} processes, pinned {pinned}: {recorded}"


@pytest.mark.parametrize("form, pinned", [("tick_once", _TICK_STARTS), ("until_event", _UNTIL_EVENT_STARTS)])
def test_a_wake_starts_the_pinned_processes(form, pinned, starts, tmp_path):
    _wake(form, tmp_path)
    _assert_starts(starts, pinned)


def test_one_extra_start_in_a_tick_turns_the_check_red(starts, tmp_path, monkeypatch):
    real = watch.poll_once

    def polling(*args, **kwargs):
        try:
            subprocess.Popen(["ssh", "-G", "box"])
        except OSError:
            pass
        return real(*args, **kwargs)

    monkeypatch.setattr(watch, "poll_once", polling)
    _wake("tick_once", tmp_path)
    with pytest.raises(AssertionError):
        _assert_starts(starts, _TICK_STARTS)


# --------------------------------------------------------------------------
# `sleep` wait loops in coordinator scripts. Loops a session types are not seen.
# --------------------------------------------------------------------------

_SHELL_SLEEP = re.compile(r"""(?:^|[;&|]|\bdo\b|\bthen\b|\{)\s*(?:sleep\s+[\d$"']|Start-Sleep\b)""")


def _sleeps(node: ast.AST) -> bool:
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            func = call.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in ("sleep", "_sleep", "sleep_fn"):
                return True
    return False


class _Loops(ast.NodeVisitor):
    def __init__(self) -> None:
        self.scope: list = []
        self.found: Counter = Counter()

    def _scoped(self, node) -> None:
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef = _scoped

    def _loop(self, node) -> None:
        if _sleeps(node):
            self.found[".".join(self.scope) or "<module>"] += 1
        self.generic_visit(node)

    visit_While = visit_For = visit_AsyncFor = _loop


def _wait_loops(root: Path) -> Counter:
    """`{"<relpath>::<scope>": count}` for Python loops that sleep, and shell or PowerShell sleep lines."""
    found: Counter = Counter()
    for directory, subdirs, names in os.walk(root / "coordinator"):
        subdirs[:] = [d for d in subdirs if d not in ("tests", "__pycache__", "node_modules")]
        for name in names:
            path = Path(directory) / name
            if name.startswith("test_") or path.suffix not in (".py", ".sh", ".ps1", ""):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            first = text[:80].split("\n", 1)[0]
            relpath = path.relative_to(root).as_posix()
            if path.suffix == ".py" or (not path.suffix and first.startswith("#!") and "python" in first):
                loops = _Loops()
                loops.visit(ast.parse(text))
                for scope, count in loops.found.items():
                    found[f"{relpath}::{scope}"] += count
            elif path.suffix in (".sh", ".ps1") or (not path.suffix and first.startswith("#!")):
                for line in text.splitlines():
                    if not line.lstrip().startswith("#") and _SHELL_SLEEP.search(line):
                        found[f"{relpath}::<shell>"] += 1
    return found


def _assert_no_new_loop(found: Counter) -> None:
    new = sorted((found - Counter(_PINNED_LOOPS)).elements())
    assert not new, f"new sleep wait loop (wait on an event, not a poll): {new}"


def test_no_new_sleep_wait_loop():
    _assert_no_new_loop(_wait_loops(_ROOT))


@pytest.mark.parametrize("name, body", [
    ("poll.py", "import time\ndef wait():\n    while True:\n        time.sleep(1)\n"),
    ("poll.sh", "#!/bin/sh\nwhile true; do sleep 1; done\n"),
    ("poll.ps1", "while ($true) { Start-Sleep -Seconds 1 }\n"),
])
def test_a_planted_wait_loop_turns_the_check_red(name, body, tmp_path):
    (tmp_path / "coordinator").mkdir()
    (tmp_path / "coordinator" / name).write_text(body, encoding="utf-8")
    with pytest.raises(AssertionError):
        _assert_no_new_loop(_wait_loops(tmp_path))


#: The wait loops already in the tree. Entries leave as loops are removed. One is added only where nothing gives an
#: event to wait on, with that reason beside it.
_PINNED_LOOPS = {
    # The engine writes the row after its reply, into a file.
    "coordinator/bin/check-dispatch-event-parity.py::_request_row": 1,
    # Samplers of a fixed step: the time that passes is what they measure.
    "coordinator/bin/process-cpu-trace.ps1::<shell>": 1,
    "coordinator/bin/warm-idle-cpu-measure.py::measure_window": 1,
    "coordinator/bin/warm-idle-cpu-measure.py::settle": 1,
    # The private supervisor shows itself in a discovery file only.
    "coordinator/bin/warm-idle-cpu-measure.py::RealPair.boot": 1,
    # The pause before a router that ended without the lease is started again.
    "coordinator/bin/unimatrix-autolink.py::restart_router": 1,
    # launchd refuses a load while the unload is finishing and tells nobody when it has.
    "coordinator/bin/unimatrix-install.py::_bootstrap_login_agent": 1,
    # The lease of another process: a blocking lock cannot be given up at the end of the wait.
    "coordinator/bin/unimatrix-peer-router.py::Router.start": 1,
    # A registration file that a reader holds open on Windows is removed on a later try.
    "coordinator/bin/unimatrix-peer-router.py::Router.stop": 1,
    "coordinator/bin/_unimatrix/adapters/agy.py::_await_endpoint": 1,
    "coordinator/bin/_unimatrix/adapters/vibe.py::_spool_lock": 1,
    "coordinator/bin/_unimatrix/codex_reap.py::reap_codex_home": 2,
    "coordinator/bin/_unimatrix/journal.py::replace": 1,
    "coordinator/bin/_unimatrix/journal.py::append": 1,
    "coordinator/bin/_unimatrix/singleton.py::watch_owner.run": 1,
    "coordinator/bin/_unimatrix/turn_liveness.py::await_until_dead": 1,
    "coordinator/bin/app-session.py::_run_validate": 2,
    "coordinator/bin/box-memory-wait-pid.py::poll_waiter": 1,
    "coordinator/bin/box-memory-wait-pid.py::tail_result": 1,
    "coordinator/bin/coordinator-external-session.py::_open": 1,
    "coordinator/bin/coordinator-host-session.py::_open": 1,
    "coordinator/bin/coordinator-safe-commit.py::_reconcile_after_indeterminate": 1,
    "coordinator/bin/coordinator-safe-commit.py::do_pathspec": 1,
    "coordinator/bin/coordinator-safe-commit.py::with_overlap_lock": 1,
    "coordinator/bin/forwarder-restart.py::_wait_port_released": 1,
    "coordinator/bin/group-em-memory-governor-wait.py::wait_for_line": 1,
    "coordinator/bin/group-em-memory-governor.py::_serve": 1,
    "coordinator/bin/group-em-memory-governor.py::run": 1,
    "coordinator/bin/lib/atomic_record.py::holder_lock": 1,
    "coordinator/bin/lib/claude_author_control/relay_posix.py::_write_all": 1,
    "coordinator/bin/lib/file_cache_trim.py::fire_trim_task": 2,
    "coordinator/bin/lib/unimatrix_box_mux.py::BrokerChannel._lock": 1,
    "coordinator/bin/measure-hot-op-process-time.py::run_door": 1,
    "coordinator/bin/measure-listener-availability.py::run_sampler": 1,
    "coordinator/bin/muse-coordinator.py::enroll_at_start": 1,
    "coordinator/bin/muse-coordinator.py::follow_run": 1,
    "coordinator/bin/muse-coordinator.py::row_follow": 1,
    "coordinator/bin/peak-cores.py::measure": 1,
    "coordinator/bin/process-churn-sample.py::sample": 1,
    "coordinator/bin/publish.py::_rename_with_retry": 1,
    "coordinator/bin/publish.py::_run_git_streaming": 1,
    "coordinator/bin/push-cadence-slow-remote-probe.py::main": 1,
    "coordinator/bin/safe-commit-kill-drill.py::poll_status": 1,
    "coordinator/bin/safe-commit-kill-drill.py::wait_for": 1,
    "coordinator/bin/safe-commit-kill-drill.py::wait_for_claim": 1,
    "coordinator/bin/safe-commit-stall-drill.py::run_wrapper": 1,
    "coordinator/bin/unimatrix-agy-doorbell.py::ring_once": 1,
    "coordinator/bin/unimatrix-agy-hook-sessionstart.py::write_rag_markers": 2,
    "coordinator/bin/unimatrix-agy-leg.py::main": 1,
    "coordinator/bin/unimatrix-agy-leg.py::nt_spool_lock": 1,
    "coordinator/bin/unimatrix-autolink.py::_record_shows": 1,
    "coordinator/bin/unimatrix-autolink.py::cmd_boot": 1,
    "coordinator/bin/unimatrix-autolink.py::cmd_restart_box": 2,
    "coordinator/bin/unimatrix-autolink.py::converge_supervisors": 1,
    "coordinator/bin/unimatrix-autolink.py::_lease_freed": 1,
    "coordinator/bin/unimatrix-bridge.py::watch_socket": 1,
    "coordinator/bin/unimatrix-bridge.py::watch_supervisor": 1,
    "coordinator/bin/unimatrix-codex-hook-sessionstart.py::_peers_lock": 1,
    "coordinator/bin/unimatrix-codex-launch.py::ensure_daemon": 1,
    "coordinator/bin/unimatrix-codex-launch.py::ensure_ws_daemon": 2,
    "coordinator/bin/unimatrix-codex-reply-roundtrip.py::run_probe": 1,
    "coordinator/bin/unimatrix-doctrine-seed.py::apply_core_selection": 1,
    "coordinator/bin/unimatrix-grok-listen.py::watch": 1,
    "coordinator/bin/unimatrix-host-guard.py::_append_record": 1,
    "coordinator/bin/unimatrix-host-parity-proof.py::PosixPty.reap": 2,
    "coordinator/bin/unimatrix-host-parity-proof.py::Prover.roster_row": 1,
    "coordinator/bin/unimatrix-inbound-gate.py::probe_box": 1,
    "coordinator/bin/unimatrix-inbox.py::_run.beat": 1,
    "coordinator/bin/unimatrix-install.py::bounce_messaging": 1,
    "coordinator/bin/unimatrix-install.py::reap_orphan_daemons": 1,
    "coordinator/bin/unimatrix-mirror-all.py::ensure_router": 1,
    "coordinator/bin/unimatrix-mirror-all.py::main": 1,
    "coordinator/bin/unimatrix-peer-codex.py::queue_turn": 1,
    "coordinator/bin/unimatrix-peer-router.py::Registration.rotate": 1,
    "coordinator/bin/unimatrix-peer-router.py::Router._inbox_poll": 1,
    "coordinator/bin/unimatrix-peer-router.py::Router._repull_mirrors": 1,
    "coordinator/bin/unimatrix-peer-router.py::Router._scan_discovered": 1,
    "coordinator/bin/unimatrix-peer-router.py::Router.drain": 1,
    "coordinator/bin/unimatrix-peer-router.py::_watch_owner": 1,
    "coordinator/bin/unimatrix-roster.py::_roster_with_reset_retry": 1,
    "coordinator/bin/unimatrix-roster.py::_serve": 1,
    "coordinator/bin/unimatrix-roster.py::read_session_json": 1,
    "coordinator/bin/unimatrix-roster.py::tree_kill_many": 1,
    "coordinator/bin/unimatrix-roster.py::wait_or_stop": 1,
    "coordinator/bin/unimatrix-roster.py::write_json_atomic": 1,
    "coordinator/bin/unimatrix-send.py::relay_outcome": 1,
    "coordinator/bin/vibe-status-companion.py::follow": 1,
    "coordinator/bin/vibe-status-companion.py::follow_tty": 1,
    "coordinator/bin/wait-for-count.py::wait_for_count": 1,
    "coordinator/bin/warm-engine-stop.py::_request_server_dump": 1,
    "coordinator/bin/with-suite-mutex::_terminate_windows_job": 1,
    "coordinator/bin/with-suite-mutex::_wait_for_free": 1,
    "coordinator/lib/percolate/dest_refresh.py::_ahead_behind": 1,
    "coordinator/lib/percolate/staged_root.py::_while_in_use": 1,
    "coordinator/lib/resolve-agent-klabauter/_resolve_agent_klabauter.py::_validate_bin_dir": 1,
    "coordinator/lib/session_ensure_branch.py::_inherit": 1,
    "coordinator/scripts/lib/dep_check.ps1::<shell>": 1,
    "coordinator/templates/bin/_machine_local.py::_read_toml_bytes_stable": 1,
    "coordinator/templates/bin/_machine_local.py::_registry_write_lock": 1,
    "coordinator/templates/bin/_machine_local.py::_release_legacy_lock": 1,
    "coordinator/templates/bin/_machine_local.py::_replace_with_retry": 1,
    "coordinator/templates/bin/_machine_local.py::_test_pause_after_failed_check": 1,
}
