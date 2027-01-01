"""guard-heavy-command-admission: each leg's deny and allow, bypass keys, lease discipline, and
registration, driven by fixture payloads and stubbed readers (no host reads)."""

from __future__ import annotations

import ast
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Dict, List, Optional

import pytest

from coordinator_core.bash_guards import _heavy_lease_store as leases
from coordinator_core.bash_guards import guard_heavy_command_admission as guard
from coordinator_core.bash_guards._heavy_admission_contract import (
    GUARD_NAME,
    KEY_FREE_RAM_FLOOR_MB,
    KEY_LEASE_RESERVE_MB,
    KEY_SESSION_BACKGROUND_CAP,
    KEY_SESSION_HEAVY_CAP,
    KEY_VITEST_MAX_WORKERS,
    KEY_WORKER_RSS_CEILING_MB,
    LeaseRecord,
    MemoryReading,
    OVERRIDE_KEYS,
    ProcRow,
)
from coordinator_core.guard_messages.testing import envelope_of
from coordinator_core.session_hub_path import hub_for_common

pytestmark = pytest.mark.complete


def _enveloped(check):
    return lambda *args, **kwargs: envelope_of(check(*args, **kwargs))

CLAUDE = ProcRow(pid=100, ppid=1, ctime=10, name="claude.exe")
# The Bash tool shell: the census only counts what runs under one.
TOOL = ProcRow(pid=150, ppid=100, ctime=15, name="bash.exe")
CALLER = ProcRow(pid=200, ppid=150, ctime=20, name="python.exe")
CONFIG = {
    KEY_FREE_RAM_FLOOR_MB: "1000",
    KEY_SESSION_HEAVY_CAP: "2",
    KEY_SESSION_BACKGROUND_CAP: "3",
    KEY_LEASE_RESERVE_MB: "500",
}


class _Prims:
    def __init__(self, rows: Optional[List[ProcRow]], alive_set=()):
        self.rows = rows
        self.alive_set = set(alive_set)

    def alive(self, pid, ctime):
        return (pid, ctime) in self.alive_set

    def creation_time(self, pid):
        return None

    def parent(self, pid):
        return None

    def image_name(self, pid):
        return None

    def snapshot(self):
        return self.rows


class _Host:
    """Mutable stub host: RAM reading, process table, config."""

    def __init__(self, avail=5000, trusted=True, rows=None, config=None):
        self.avail = avail
        self.trusted = trusted
        self.rows = [CLAUDE, TOOL, CALLER] if rows is None else rows
        self.config = dict(CONFIG) if config is None else config
        self.ram_reads = 0
        self.exited = set()

    def prims(self):
        live = {(r.pid, r.ctime) for r in (self.rows or ()) if r.pid not in self.exited}
        return _Prims(self.rows, alive_set=live)

    def reading(self):
        self.ram_reads += 1
        return MemoryReading(self.avail, self.trusted, "stub")


@pytest.fixture()
def host(tmp_path, monkeypatch):
    h = _Host()
    monkeypatch.setattr(leases, "leases_dir", lambda: tmp_path / "leases")
    monkeypatch.setattr(guard, "_read_config", lambda: h.config)
    monkeypatch.setattr(guard, "_primitives", h.prims)
    monkeypatch.setattr(guard, "_read_available", h.reading)
    monkeypatch.setattr(guard, "_workflow_runs_of", lambda payload: [])
    monkeypatch.setattr(guard, "_read_box_hold", lambda: None)
    monkeypatch.delenv("CLAUDE_PID", raising=False)
    monkeypatch.setattr(guard, "_deny_log_path", lambda: tmp_path / "would-deny.jsonl")
    monkeypatch.setattr(guard, "_working_set_mb", lambda pid: h.working_sets.get(pid))
    h.working_sets = {}
    return h


def _payload(command, *, agent_id=None, agent_type=None, background=False, env=None, cwd=None, tool="Bash", transcript_path=None):
    p = {
        "tool_name": tool,
        "tool_input": {"command": command, "run_in_background": background},
        "session_id": "sess-heavy",
        "pid": CALLER.pid,
    }
    if cwd is not None:
        p["cwd"] = str(cwd)
    if transcript_path is not None:
        p["transcript_path"] = transcript_path
    if agent_id is not None:
        p["agent_id"] = agent_id
    if agent_type is not None:
        p["agent_type"] = agent_type
    if env is not None:
        p["env"] = env
    return p


def _log_lines(tmp_path) -> List[dict]:
    path = tmp_path / "would-deny.jsonl"
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_would_deny_log_keeps_one_rotated_generation(tmp_path, monkeypatch):
    path = tmp_path / "would-deny.jsonl"
    monkeypatch.setattr(guard, "_deny_log_path", lambda: path)
    monkeypatch.setattr(guard, "MAX_DENY_LOG_BYTES", 20)
    for n in range(3):
        guard._append_log({"attempt": n})
    assert _log_lines(tmp_path) == [{"attempt": 2}]
    assert json.loads(path.with_suffix(".jsonl.1").read_text()) == {"attempt": 1}


_LOCK_HOLDER = """
import sys
from pathlib import Path
from coordinator_core.locked_write import held_lock
with held_lock(Path(sys.argv[1]), timeout=5, holder_label="test-holder"):
    print("held", flush=True)
    sys.stdin.readline()
"""


def _hold_log_lock_in_second_process(path):
    import subprocess

    proc = subprocess.Popen(
        [sys.executable, "-c", _LOCK_HOLDER, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_a_contended_would_deny_log_lock_never_changes_the_verdict(host, tmp_path, capsys):
    host.avail = 1400
    host.rows = host.rows + [ProcRow(pid=777, ppid=1, ctime=7, name="claude.exe")]
    leases.write_lease(
        leases.LeaseRecord(
            holder_pid=777, holder_ctime=7, session_pid=777, session_ctime=7,
            heavy_class="build", admitted_at=time.time(),
        )
    )
    log = tmp_path / "would-deny.jsonl"
    holder = _hold_log_lock_in_second_process(log)
    try:
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
    finally:
        holder.stdin.write("\n")
        holder.stdin.close()
        holder.wait(timeout=30)
    assert not log.exists()
    assert "failed to write would-deny log" in capsys.readouterr().err
    assert _enveloped(guard.check)(_payload("pnpm build")) is None
    assert [l for l in _log_lines(tmp_path) if l.get("kind") == "ram-floor-advisory"]


def _reason(result) -> str:
    return result["hookSpecificOutput"]["permissionDecisionReason"]


def _is_deny(result) -> bool:
    return result is not None and result["hookSpecificOutput"].get("permissionDecision") == "deny"


def _lease_files(tmp_path) -> List[Path]:
    d = tmp_path / "leases"
    return sorted(d.glob("*.json")) if d.exists() else []


class TestLightPath:
    def test_light_foreground_command_reads_nothing(self, monkeypatch):
        def boom(*a, **k):
            raise AssertionError("light path touched a reader")

        for name in ("_read_config", "_primitives", "_read_available", "_workflow_runs_of"):
            monkeypatch.setattr(guard, name, boom)
        assert _enveloped(guard.check)(_payload("git status")) is None
        assert _enveloped(guard.check)(_payload("grep tsc README.md", agent_id="deadbeef0123")) is None

    @pytest.mark.parametrize("payload", [None, [], {}, {"tool_name": "Read"}, _payload("")])
    def test_malformed_or_foreign_payload_allows(self, payload):
        assert _enveloped(guard.check)(payload) is None

    def test_non_string_command_allows(self):
        assert _enveloped(guard.check)({"tool_name": "Bash", "tool_input": {"command": 5}}) is None


class TestIdentityLeg:
    def test_subagent_tsc_is_denied_naming_the_gate(self, host):
        out = _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123", agent_type="general-purpose"))
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
        text = _reason(out)
        assert GUARD_NAME in text and "identity" in text and "typecheck" in text
        assert host.ram_reads == 0

    @pytest.mark.parametrize(
        "agent_type",
        ["general-purpose", "Explore", "workflow-subagent", "unknown", "", "aliza-0123456789abcdef"],
    )
    def test_unlisted_caller_classes_are_denied(self, host, agent_type):
        out = _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123", agent_type=agent_type))
        assert out is not None and "identity" in _reason(out)

    def test_absent_agent_type_with_agent_id_is_denied(self, host):
        assert _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123")) is not None

    def test_main_thread_is_admitted(self, host):
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None

    def test_main_thread_with_bare_agent_type_is_admitted(self, host):
        assert _enveloped(guard.check)(_payload("tsc --noEmit", agent_type="coordinator:staff-eng")) is None

    def test_listed_persona_is_admitted(self, host):
        assert _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123", agent_type="coordinator:staff-eng")) is None

    def test_listed_persona_spawned_by_a_workflow_is_denied(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_workflow_runs_of", lambda payload: ["run-1"])
        out = _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123", agent_type="coordinator:staff-eng"))
        assert out is not None and "workflow run" in _reason(out)

    def test_main_thread_never_consults_workflow_runs(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_workflow_runs_of", lambda payload: pytest.fail("consulted"))
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None

    def test_a_denied_identity_writes_no_lease(self, host, tmp_path):
        _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123", agent_type="general-purpose"))
        assert _lease_files(tmp_path) == []


class TestRamLeg:
    def test_above_floor_admits_and_writes_one_lease(self, host, tmp_path):
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        (lease,) = _lease_files(tmp_path)
        rec = json.loads(lease.read_text(encoding="utf-8"))
        assert (rec["holder_pid"], rec["holder_ctime"]) == (CLAUDE.pid, CLAUDE.ctime)
        assert rec["heavy_class"] == "build"

    def test_below_floor_denies_naming_holders(self, host, tmp_path):
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        host.avail = 900
        out = _enveloped(guard.check)(_payload("pnpm build"))
        text = _reason(out)
        assert GUARD_NAME in text and "ram-floor" in text
        assert "pid 100" in text and "build" in text
        assert len(_lease_files(tmp_path)) == 1

    def test_denied_call_writes_no_lease(self, host, tmp_path):
        host.avail = 900
        assert _enveloped(guard.check)(_payload("pnpm build")) is not None
        assert _lease_files(tmp_path) == []

    def test_dead_holder_lease_is_reaped_on_the_next_call(self, host, tmp_path):
        leases.write_lease(
            leases.LeaseRecord(
                holder_pid=999, holder_ctime=5, session_pid=999, session_ctime=5,
                heavy_class="build", admitted_at=time.time(),
            )
        )
        assert len(_lease_files(tmp_path)) == 1
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        holders = [json.loads(p.read_text(encoding="utf-8"))["holder_pid"] for p in _lease_files(tmp_path)]
        assert holders == [CLAUDE.pid]

    def _other_session_lease(self, host):
        leases.write_lease(
            leases.LeaseRecord(
                holder_pid=777, holder_ctime=7, session_pid=777, session_ctime=7,
                heavy_class="build", admitted_at=time.time(),
            )
        )
        host.rows = host.rows + [ProcRow(pid=777, ppid=1, ctime=7, name="claude.exe")]

    def test_another_sessions_unattributed_lease_is_a_hint_when_raw_memory_clears_the_floor(self, host, tmp_path):
        host.avail = 1400  # raw clears floor 1000; 1400 - 500 reserved does not
        self._other_session_lease(host)
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        assert [l for l in _log_lines(tmp_path) if l.get("kind") == "ram-floor-advisory"]

    def test_another_sessions_unattributed_lease_does_not_rescue_raw_memory_under_the_floor(self, host, tmp_path):
        host.avail = 900
        self._other_session_lease(host)
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert out is not None and "ram-floor" in _reason(out)
        assert "BLOCKED" not in _reason(out) and "wait for a holder" in _reason(out).lower()
        assert len(_lease_files(tmp_path)) == 1

    def test_requesting_sessions_own_unattributed_lease_never_blocks_it(self, host, tmp_path):
        host.avail = 1400
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        assert len(_lease_files(tmp_path)) == 2

    def test_unreadable_ram_denies(self, host):
        host.trusted = False
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert out is not None and "unreadable or untrusted" in _reason(out)

    def test_none_reading_denies(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_read_available", lambda: MemoryReading(None, False, "stub"))
        assert _enveloped(guard.check)(_payload("pnpm build")) is not None

    @pytest.mark.parametrize("missing", [KEY_FREE_RAM_FLOOR_MB, KEY_LEASE_RESERVE_MB])
    def test_unconfigured_floor_denies_naming_setup(self, host, missing):
        del host.config[missing]
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert "unconfigured" in _reason(out) and "agent-klabauter install" in _reason(out)

    @pytest.mark.parametrize("bad", ["", "abc", "0", "-5"])
    def test_malformed_floor_denies(self, host, bad):
        host.config[KEY_FREE_RAM_FLOOR_MB] = bad
        assert _enveloped(guard.check)(_payload("pnpm build")) is not None


class TestRamDenyText:
    def test_ram_deny_text_carries_no_blocked_prefix(self, host):
        host.avail = 900
        assert "BLOCKED" not in _reason(_enveloped(guard.check)(_payload("pnpm build")))

    def test_the_guard_never_trims_the_file_cache(self, host):
        """The governor owns the trim; the hook path names no trim and spawns nothing."""
        host.avail = 900
        assert "trim" not in _reason(_enveloped(guard.check)(_payload("pnpm build")))


class TestScopedCarveOut:
    def test_scoped_test_run_skips_the_ram_leg_and_writes_no_lease(self, host, tmp_path):
        host.avail = 1
        out = _enveloped(guard.check)(_payload("python -m pytest coordinator_core/bash_guards/tests/test_host_probe.py::test_x"))
        assert out is None
        assert host.ram_reads == 0
        assert _lease_files(tmp_path) == []

    def test_scoped_run_by_a_non_test_runner_subagent_is_identity_denied(self, host):
        cmd = "python -m pytest coordinator_core/bash_guards/tests/test_host_probe.py"
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:staff-eng"))
        assert _is_deny(out) and "identity leg" in _reason(out)

    def test_scoped_run_by_an_executor_is_admitted_past_identity(self, host):
        cmd = "python -m pytest coordinator_core/bash_guards/tests/test_host_probe.py"
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        assert not _is_deny(out)

    def test_bare_tier_run_by_a_subagent_is_denied(self, host):
        for agent_type, leg in (("coordinator:staff-eng", "identity leg"), ("coordinator:executor", "scope leg")):
            out = _enveloped(guard.check)(_payload("python -m pytest", agent_id="deadbeef0123", agent_type=agent_type))
            assert _is_deny(out) and leg in _reason(out)


class TestLikenessSpecialistPytest:
    CMDS = [
        "cd tools/likeness-prototype && python -m pytest -q tests/test_conform_keypoints.py 2>&1 | tail -8",
        "python -m pytest",
    ]

    @pytest.mark.parametrize(
        "agent_type",
        ["holodeck-control:ue-metahuman-likeness-specialist", "holodeck-control:ue-other-specialist"],
    )
    @pytest.mark.parametrize("cmd", CMDS)
    def test_a_specialist_pytest_is_refused(self, host, cmd, agent_type):
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type=agent_type))
        assert _is_deny(out) and "identity leg" in _reason(out)


class TestXdistPytest:
    CMD = "python -m pytest -n 4 coordinator_core/bash_guards/tests/test_host_probe.py"

    def test_main_thread_xdist_run_is_refused_on_low_memory(self, host):
        host.avail = 1
        out = _enveloped(guard.check)(_payload(self.CMD))
        assert out is not None and "ram-floor" in _reason(out)

    def test_main_thread_xdist_run_is_admitted_with_memory_and_leased(self, host, tmp_path):
        assert _enveloped(guard.check)(_payload(self.CMD)) is None
        assert host.ram_reads == 1
        assert len(_lease_files(tmp_path)) == 1

    def test_executor_xdist_run_is_refused_without_the_ram_leg(self, host, tmp_path):
        host.avail = 1
        out = _enveloped(guard.check)(_payload(self.CMD, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        assert _is_deny(out) and "scope leg" in _reason(out)
        assert host.ram_reads == 0 and _lease_files(tmp_path) == []

    def test_single_worker_scoped_run_is_refused_for_an_executor(self, host):
        cmd = "python -m pytest -n 1 coordinator_core/bash_guards/tests/test_host_probe.py"
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        assert _is_deny(out) and "scope leg" in _reason(out)


class TestFewFileScopedPytest:
    CMD = ("python -m pytest -p no:cacheprovider -q -n 0 "
           "coordinator_core/bash_guards/tests/test_host_probe.py coordinator_core/bash_guards/tests/test_other.py")
    EXEC = {"agent_id": "deadbeef0123", "agent_type": "coordinator:executor"}

    def test_a_two_file_scoped_run_is_admitted_for_an_executor_with_no_lease(self, host, tmp_path):
        assert not _is_deny(_enveloped(guard.check)(_payload(self.CMD, **self.EXEC)))
        assert _lease_files(tmp_path) == []

    def test_a_two_file_scoped_run_meets_the_ceiling_leg_for_an_executor(self, host, tmp_path):
        host.avail = 1
        out = _enveloped(guard.check)(_payload(self.CMD, **self.EXEC))
        assert _is_deny(out) and "ceiling leg" in _reason(out)
        assert _lease_files(tmp_path) == []

    def test_a_file_count_past_the_cap_is_refused_on_the_scope_leg(self, host):
        files = " ".join("coordinator_core/t/test_%d.py" % i for i in range(30))
        out = _enveloped(guard.check)(_payload("python -m pytest -n 0 " + files, **self.EXEC))
        assert _is_deny(out) and "scope leg" in _reason(out)

    def test_a_twelve_file_run_is_still_admitted(self, host):
        files = " ".join("coordinator_core/t/test_%d.py" % i for i in range(12))
        assert not _is_deny(_enveloped(guard.check)(_payload("python -m pytest -n 0 " + files, **self.EXEC)))

    def test_a_directory_target_is_refused(self, host):
        out = _enveloped(guard.check)(_payload("python -m pytest -n 0 coordinator_core a.py", **self.EXEC))
        assert _is_deny(out) and "scope leg" in _reason(out)

    def test_an_executor_bounded_test_tier_command_meets_the_scope_leg(self, host, monkeypatch):
        from coordinator_core.bash_guards import _heavy_admission_contract as contract

        cls = contract.Classification(contract.HeavyClass.TEST_TIER, False, False, False, True, False)
        monkeypatch.setattr(guard, "classify", lambda *a, **k: cls)
        assert not _is_deny(_enveloped(guard.check)(_payload("python -m pytest -n 0 x.py y.py", **self.EXEC)))
        out = _enveloped(guard.check)(_payload("python -m pytest", **self.EXEC))
        assert _is_deny(out) and "scope leg" in _reason(out)


class TestOverlayPythonCli:
    CMD = (
        "cd /fixture/likeness-prototype; python -m likeness.dense_map_2d.overlay "
        "--run-key 2026-10-27-hrn-photo-run --photos-key fifa-photos "
        "--out-key 2026-10-27-dv01-end/png-kane > scratch/dv01-c3-overlay.log 2>&1"
    )

    def test_executor_is_admitted(self, host):
        out = _enveloped(guard.check)(_payload(self.CMD, agent_id="a1", agent_type="coordinator:executor"))
        assert not _is_deny(out)
        assert host.ram_reads == 0

    def test_main_thread_passes_identity_and_meets_the_ram_leg(self, host, tmp_path):
        assert _enveloped(guard.check)(_payload(self.CMD)) is None
        assert host.ram_reads >= 1
        assert len(_lease_files(tmp_path)) == 1
        host.avail = 900
        out = _enveloped(guard.check)(_payload(self.CMD))
        assert out is not None and "ram-floor" in _reason(out)

    @pytest.mark.parametrize(
        "cmd", ["python -m json.tool", "python -m likeness.dense_map_2d.other"]
    )
    def test_light_python_modules_are_not_gated_for_an_executor(self, host, cmd):
        assert _enveloped(guard.check)(_payload(cmd, agent_id="a1", agent_type="coordinator:executor")) is None


class TestBoxHoldLeg:
    SCOPED = "python -m pytest coordinator_core/bash_guards/tests/test_host_probe.py::test_x"

    @staticmethod
    def _hold(session="sess-em", expires=None):
        from coordinator_core.group_em.box_hold import Hold

        t = time.time()
        return Hold(session, "swap pressure", t, t + 600 if expires is None else expires)

    def test_a_scoped_test_from_another_session_is_denied_under_a_live_hold(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_read_box_hold", lambda: self._hold())
        out = _enveloped(guard.check)(_payload(self.SCOPED))
        text = _reason(out)
        assert "box-hold" in text and "sess-em" in text and "swap pressure" in text
        assert "gate-blocker: guard-denied" in text
        assert host.ram_reads == 0

    def test_an_agent_python_run_is_admitted_under_a_live_hold(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_read_box_hold", lambda: self._hold())
        out = _enveloped(guard.check)(
            _payload("python -I -c 'print(1)'", agent_id="deadbeef0123", agent_type="coordinator:test-runner")
        )
        assert not _is_deny(out)

    def test_an_agent_pytest_under_a_live_hold_is_refused_by_the_shared_verdict(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_read_box_hold", lambda: self._hold())
        out = _enveloped(guard.check)(_payload(self.SCOPED, agent_id="deadbeef0123", agent_type="coordinator:staff-eng"))
        assert _is_deny(out) and "identity leg" in _reason(out)

    def test_an_executor_scoped_pytest_under_a_live_hold_is_refused_on_the_ceiling_leg(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_read_box_hold", lambda: self._hold())
        out = _enveloped(guard.check)(_payload(self.SCOPED, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        assert _is_deny(out) and "ceiling leg" in _reason(out)

    def test_the_holder_session_is_admitted(self, host, monkeypatch):
        monkeypatch.setattr(guard, "_read_box_hold", lambda: self._hold("sess-heavy"))
        assert _enveloped(guard.check)(_payload(self.SCOPED)) is None

    def test_an_expired_or_malformed_record_admits(self, host, monkeypatch, tmp_path):
        from coordinator_core.group_em import box_hold

        monkeypatch.undo()
        monkeypatch.setattr(guard, "_read_config", lambda: host.config)
        monkeypatch.setattr(guard, "_primitives", host.prims)
        monkeypatch.setattr(guard, "_read_available", host.reading)
        monkeypatch.setattr(guard, "_deny_log_path", lambda: tmp_path / "would-deny.jsonl")
        monkeypatch.setattr(leases, "leases_dir", lambda: tmp_path / "leases")
        monkeypatch.setattr(box_hold, "_hold_path", lambda directory=None: tmp_path / "hold.json")
        (tmp_path / "hold.json").write_text("{not json", encoding="utf-8")
        assert _enveloped(guard.check)(_payload(self.SCOPED)) is None
        (tmp_path / "hold.json").write_text(
            json.dumps({"set_by_session": "x", "reason": "r", "set_at": 1, "expires_at": 2}), encoding="utf-8"
        )
        assert _enveloped(guard.check)(_payload(self.SCOPED)) is None

    def test_a_light_command_never_reads_the_hold(self, host, monkeypatch):
        def boom():
            raise AssertionError("hold read for a light command")

        monkeypatch.setattr(guard, "_read_box_hold", boom)
        assert _enveloped(guard.check)(_payload("git status")) is None

    def test_the_bypass_key_admits_and_logs(self, host, monkeypatch, tmp_path):
        (tmp_path / ".git").mkdir()
        monkeypatch.setattr(guard, "_read_box_hold", lambda: self._hold())
        env = {OVERRIDE_KEYS["box-hold"]: "1"}
        assert _enveloped(guard.check)(_payload(self.SCOPED, env=env, cwd=tmp_path)) is None
        logs = list(hub_for_common(tmp_path / ".git").rglob("overrides.log"))
        assert OVERRIDE_KEYS["box-hold"] in "".join(p.read_text(encoding="utf-8") for p in logs)


class TestSessionCapLeg:
    def _heavy_rows(self, n):
        return [CLAUDE, TOOL, CALLER] + [
            ProcRow(pid=300 + i, ppid=TOOL.pid, ctime=30 + i, name="node.exe") for i in range(n)
        ]

    def _advice(self, out) -> str:
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow" and "permissionDecisionReason" not in hso
        return hso["additionalContext"]

    def test_at_the_heavy_cap_admits_with_an_advisory_naming_the_pids(self, host):
        host.rows = self._heavy_rows(2)
        text = self._advice(_enveloped(guard.check)(_payload("pnpm build")))
        assert "holds 2 live heavy commands" in text and "300" in text and "301" in text

    def test_a_dead_pid_and_a_foreign_orphan_do_not_fill_the_cap(self, host, monkeypatch):
        from coordinator_core.bash_guards import _session_census as census_mod

        orphan = [ProcRow(900, 9999, 31, "bash.exe"), ProcRow(901, 900, 32, "node.exe")]
        host.rows = self._heavy_rows(1) + orphan
        host.exited = {300}
        host.config[KEY_SESSION_HEAVY_CAP] = "1"
        monkeypatch.setattr(
            census_mod, "command_line", lambda pid: "node other-repo/dist/headless/cli.js texture-sources"
        )
        leases.write_lease(
            LeaseRecord(CLAUDE.pid, CLAUDE.ctime, CLAUDE.pid, CLAUDE.ctime, "test_tier", time.time(), CALLER.ctime)
        )
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        assert 900 not in {r.holder_pid for r in leases.live_leases()}

    def test_an_orphan_whose_command_names_the_class_is_still_claimed(self, host, monkeypatch):
        from coordinator_core.bash_guards import _session_census as census_mod

        orphan = [ProcRow(900, 9999, 31, "bash.exe"), ProcRow(901, 900, 32, "node.exe")]
        host.rows = [CLAUDE, TOOL, CALLER] + orphan
        monkeypatch.setattr(census_mod, "command_line", lambda pid: "node vitest run tests/x.test.ts")
        leases.write_lease(
            LeaseRecord(CLAUDE.pid, CLAUDE.ctime, CLAUDE.pid, CLAUDE.ctime, "test_tier", time.time(), CALLER.ctime)
        )
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        assert 900 in {r.holder_pid for r in leases.live_leases()}

    def _orphan_claimed(self, host, monkeypatch, heavy_class, line):
        from coordinator_core.bash_guards import _session_census as census_mod

        orphan = [ProcRow(900, 9999, 31, "bash.exe"), ProcRow(901, 900, 32, "node.exe")]
        host.rows = [CLAUDE, TOOL, CALLER] + orphan
        monkeypatch.setattr(census_mod, "command_line", lambda pid: line)
        leases.write_lease(
            LeaseRecord(CLAUDE.pid, CLAUDE.ctime, CLAUDE.pid, CLAUDE.ctime, heavy_class, time.time(), CALLER.ctime)
        )
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        return 900 in {r.holder_pid for r in leases.live_leases()}

    def test_an_unreadable_command_line_is_not_claimed(self, host, monkeypatch):
        assert not self._orphan_claimed(host, monkeypatch, "test_tier", None)

    def test_a_class_without_tokens_still_claims_any_tree(self, host, monkeypatch):
        from types import SimpleNamespace

        from coordinator_core.bash_guards import _session_census as census_mod

        monkeypatch.setattr(census_mod, "command_line", lambda pid: "node other/cli.js")
        tree = SimpleNamespace(heavy=[ProcRow(901, 900, 32, "node.exe")])
        assert "ue" not in guard._CLASS_TOKENS
        assert guard._tree_fits_lease(tree, SimpleNamespace(heavy_class="ue"))
        assert not guard._tree_fits_lease(tree, SimpleNamespace(heavy_class="test_tier"))

    @pytest.mark.parametrize(
        "cls, line",
        [
            ("build", "node ./work/build/cli.js texture-sources"),
            ("test_tier", "node /home/u/latest/server.js --mode make"),
            ("test_tier", "python worker.py test"),
        ],
    )
    def test_a_class_word_in_a_path_or_later_arg_is_not_claimed(self, host, monkeypatch, cls, line):
        assert not self._orphan_claimed(host, monkeypatch, cls, line)

    def test_a_class_word_as_the_executable_or_second_word_is_claimed(self, host, monkeypatch):
        assert self._orphan_claimed(host, monkeypatch, "build", "./x/pnpm.cjs run build")

    def test_a_pid_reached_twice_is_counted_once(self):
        from coordinator_core.bash_guards import _session_census as census_mod

        a = ProcRow(44448, 1, 30, "node.exe")
        twin = ProcRow(44448, 1, 30, "node.exe")
        prims = _Prims([a], alive_set={(44448, 30)})
        assert census_mod.live_heavy_commands([a, twin], prims) == [a]

    def test_a_heavy_launch_over_the_cap_is_never_denied_and_writes_its_lease(self, host, tmp_path):
        host.rows = self._heavy_rows(4)
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert "holds 4 live heavy commands" in self._advice(out)
        assert len(_lease_files(tmp_path)) == 1

    def test_under_the_heavy_cap_admits(self, host):
        host.rows = self._heavy_rows(1)
        assert _enveloped(guard.check)(_payload("pnpm build")) is None

    def test_callers_own_wrapper_chain_is_not_counted(self, host):
        host.config[KEY_SESSION_HEAVY_CAP] = "1"
        assert _enveloped(guard.check)(_payload("pnpm build")) is None

    def _chain(self, base, ctime):
        """pnpm -> tsx (node) -> node under the tool shell: one command, three heavy images."""
        return [
            ProcRow(pid=base, ppid=TOOL.pid, ctime=ctime, name="pnpm.exe"),
            ProcRow(pid=base + 1, ppid=base, ctime=ctime + 1, name="node.exe"),
            ProcRow(pid=base + 2, ppid=base + 1, ctime=ctime + 2, name="node.exe"),
        ]

    def test_one_multi_process_chain_counts_as_one_command(self, host):
        host.rows = [CLAUDE, TOOL, CALLER] + self._chain(300, 30)
        assert _enveloped(guard.check)(_payload("pnpm build")) is None

    def test_two_separate_chains_at_cap_advise_naming_the_roots(self, host):
        host.rows = [CLAUDE, TOOL, CALLER] + self._chain(300, 30) + self._chain(310, 40)
        text = self._advice(_enveloped(guard.check)(_payload("pnpm build")))
        assert "holds 2 live heavy commands" in text and "300" in text and "310" in text
        assert "301" not in text and "312" not in text

    def test_three_chains_over_cap_advise(self, host):
        host.rows = [CLAUDE, TOOL, CALLER] + self._chain(300, 30) + self._chain(310, 40) + self._chain(320, 50)
        assert "holds 3 live heavy commands" in self._advice(_enveloped(guard.check)(_payload("pnpm build")))

    def test_a_heavy_launcher_above_claude_still_counts_the_sessions_commands(self, host):
        launcher = ProcRow(pid=50, ppid=1, ctime=5, name="npx.exe")
        claude = ProcRow(pid=100, ppid=50, ctime=10, name="claude.exe")
        host.rows = [launcher, claude, TOOL, CALLER] + self._chain(300, 30) + self._chain(310, 40)
        assert "holds 2 live heavy commands" in self._advice(_enveloped(guard.check)(_payload("pnpm build")))

    def test_a_heavy_command_that_exited_after_the_snapshot_is_not_counted(self, host):
        host.rows = [CLAUDE, TOOL, CALLER] + self._chain(300, 30) + self._chain(310, 40)
        host.exited = {300, 301}
        assert _enveloped(guard.check)(_payload("pnpm build")) is None

    def test_dead_roots_are_not_named_in_the_cap_advisory(self, host):
        host.config = dict(CONFIG, **{KEY_SESSION_HEAVY_CAP: "2"})
        host.rows = [CLAUDE, TOOL, CALLER] + self._chain(300, 30) + self._chain(310, 40) + self._chain(320, 50)
        host.exited = {300, 301}
        text = self._advice(_enveloped(guard.check)(_payload("pnpm build")))
        assert "holds 2 live heavy commands" in text and "300" not in text

    def test_a_light_poller_script_is_not_counted(self, host, monkeypatch):
        from coordinator_core.bash_guards import _session_census as census_mod

        poller = [ProcRow(700, 150, 60, "python.exe"), ProcRow(701, 150, 61, "python.exe")]
        host.rows = [CLAUDE, TOOL, CALLER] + self._chain(300, 30) + poller
        monkeypatch.setattr(census_mod, "command_line", lambda pid: "python scratch/pr_watch.py 12")
        assert _enveloped(guard.check)(_payload("pnpm build")) is None

    def test_a_python_command_that_is_not_a_light_script_still_counts(self, host, monkeypatch):
        from coordinator_core.bash_guards import _session_census as census_mod

        other = [ProcRow(700, 150, 60, "python.exe"), ProcRow(701, 150, 61, "python.exe")]
        host.rows = [CLAUDE, TOOL, CALLER] + self._chain(300, 30) + other
        monkeypatch.setattr(census_mod, "command_line", lambda pid: "python -m pytest tests/x.py")
        assert "holds 3 live heavy commands" in self._advice(_enveloped(guard.check)(_payload("pnpm build")))

    def test_background_shells_over_cap_warn_naming_the_pids(self, host):
        host.rows = [CLAUDE, TOOL, CALLER] + [
            ProcRow(pid=400 + i, ppid=CLAUDE.pid, ctime=40 + i, name="bash.exe") for i in range(3)
        ]
        out = _enveloped(guard.check)(_payload("sleep 600", background=True))
        hso = out["hookSpecificOutput"]
        assert hso["permissionDecision"] == "allow" and "updatedInput" not in hso
        assert "background" in hso["additionalContext"] and "400" in hso["additionalContext"]

    def _shell_rows(self, n):
        return [CLAUDE, TOOL, CALLER] + [
            ProcRow(pid=400 + i, ppid=CLAUDE.pid, ctime=40 + i, name="bash.exe") for i in range(n)
        ]

    def test_exited_shells_in_the_snapshot_are_not_counted(self, host):
        host.rows = self._shell_rows(5)
        host.exited = {401, 402, 403}
        assert _enveloped(guard.check)(_payload("sleep 600", background=True)) is None

    def test_only_live_shells_are_named_when_some_exited(self, host):
        host.rows = self._shell_rows(5)
        host.exited = {403}
        text = _enveloped(guard.check)(_payload("sleep 600", background=True))["hookSpecificOutput"]["additionalContext"]
        assert "holds 4 live background shells" in text and "403" not in text and "400" in text

    def test_background_light_command_under_cap_admits(self, host, tmp_path):
        assert _enveloped(guard.check)(_payload("sleep 600", background=True)) is None
        assert _lease_files(tmp_path) == []

    def test_admitted_heavy_background_launch_ignores_open_light_shells(self, host):
        host.rows = self._shell_rows(7)
        assert _enveloped(guard.check)(_payload("pnpm build", background=True)) is None

    def test_heavy_background_launch_at_the_heavy_cap_advises_on_heavy_not_shells(self, host):
        host.rows = self._heavy_rows(2) + [
            ProcRow(pid=400 + i, ppid=CLAUDE.pid, ctime=40 + i, name="bash.exe") for i in range(7)
        ]
        text = self._advice(_enveloped(guard.check)(_payload("pnpm build", background=True)))
        assert "holds 2 live heavy commands" in text and "background shells" not in text

    def test_foreground_light_command_ignores_shell_count(self, host):
        host.rows = [CLAUDE, TOOL, CALLER] + [
            ProcRow(pid=400 + i, ppid=CLAUDE.pid, ctime=40 + i, name="bash.exe") for i in range(9)
        ]
        assert _enveloped(guard.check)(_payload("ls")) is None

    def test_unreadable_process_table_denies(self, host):
        host.rows = None
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert out is not None and "unreadable" in _reason(out)

    def test_unresolvable_anchor_denies(self, host):
        host.rows = [CALLER]
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert out is not None and "no session anchor" in _reason(out)

    def test_reparented_background_caller_resolves_its_anchor_on_linux(self, host, monkeypatch):
        from coordinator_core.bash_guards import _session_census as census

        monkeypatch.setattr(census, "_reparent_fallback_enabled", lambda: True)
        host.rows = [
            ProcRow(pid=1, ppid=0, ctime=1, name="systemd"),
            ProcRow(pid=100, ppid=1, ctime=10, name="claude"),
            ProcRow(pid=CALLER.pid, ppid=1, ctime=CALLER.ctime, name="python3"),
        ]
        anchor = census.resolve_anchor({"pid": CALLER.pid}, host.prims, snapshot=host.rows)
        assert anchor is not None and anchor.pid == 100

    def test_heavy_launch_with_no_session_host_still_denies_on_linux(self, host, monkeypatch):
        from coordinator_core.bash_guards import _session_census as census

        monkeypatch.setattr(census, "_reparent_fallback_enabled", lambda: True)
        host.rows = [ProcRow(pid=1, ppid=0, ctime=1, name="systemd"),
                     ProcRow(pid=CALLER.pid, ppid=1, ctime=CALLER.ctime, name="python3")]
        out = _enveloped(guard.check)(_payload("pnpm build", background=True))
        assert out is not None and "no session anchor" in _reason(out)

    def test_unresolvable_anchor_admits_a_light_background_launch(self, host):
        host.rows = [CALLER]
        assert _enveloped(guard.check)(_payload("sleep 600", background=True)) is None

    def test_unconfigured_cap_denies(self, host):
        del host.config[KEY_SESSION_HEAVY_CAP]
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert "unconfigured" in _reason(out)

    def test_admitted_call_narrows_an_earlier_unattributed_lease(self, host, tmp_path):
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        host.rows = self._heavy_rows(1)
        host.avail = 9000
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        holders = sorted(json.loads(p.read_text(encoding="utf-8"))["holder_pid"] for p in _lease_files(tmp_path))
        assert holders == [CLAUDE.pid, 300]


class TestOverrideKeys:
    @pytest.fixture()
    def repo(self, tmp_path):
        (tmp_path / ".git").mkdir()
        return tmp_path

    def _log(self, repo) -> str:
        logs = list(hub_for_common(repo / ".git").rglob("overrides.log"))
        return "".join(p.read_text(encoding="utf-8") for p in logs)

    def test_identity_key_bypasses_only_the_identity_leg(self, host, repo):
        env = {OVERRIDE_KEYS["identity"]: "1"}
        host.avail = 900
        out = _enveloped(guard.check)(
            _payload("tsc --noEmit", agent_id="d", agent_type="general-purpose", env=env, cwd=repo)
        )
        assert out is not None and "ram-floor" in _reason(out)
        assert OVERRIDE_KEYS["identity"] in self._log(repo)

    def test_ram_key_bypasses_only_the_ram_leg(self, host, repo):
        env = {OVERRIDE_KEYS["ram-floor"]: "1"}
        host.avail = 1
        assert _enveloped(guard.check)(_payload("pnpm build", env=env, cwd=repo)) is None
        out = _enveloped(guard.check)(
            _payload("pnpm build", agent_id="d", agent_type="general-purpose", env=env, cwd=repo)
        )
        assert out is not None and "identity" in _reason(out)
        assert OVERRIDE_KEYS["ram-floor"] in self._log(repo)

    def test_session_cap_key_bypasses_only_the_cap_leg(self, host, repo):
        env = {OVERRIDE_KEYS["session-cap"]: "1"}
        host.rows = [CLAUDE, TOOL, CALLER] + [
            ProcRow(pid=300 + i, ppid=TOOL.pid, ctime=30 + i, name="node.exe") for i in range(5)
        ]
        assert _enveloped(guard.check)(_payload("pnpm build", env=env, cwd=repo)) is None
        host.avail = 1
        assert _enveloped(guard.check)(_payload("pnpm build", env=env, cwd=repo)) is not None
        assert OVERRIDE_KEYS["session-cap"] in self._log(repo)

    def test_without_a_key_nothing_is_logged(self, host, repo):
        _enveloped(guard.check)(_payload("pnpm build", cwd=repo))
        assert self._log(repo) == ""

    def test_a_key_set_to_anything_but_one_does_not_bypass(self, host, repo):
        env = {OVERRIDE_KEYS["ram-floor"]: "true"}
        host.avail = 1
        assert _enveloped(guard.check)(_payload("pnpm build", env=env, cwd=repo)) is not None

    def test_no_payload_field_admits(self, host):
        p = _payload("tsc --noEmit", agent_id="d", agent_type="general-purpose")
        p.update({"justification": "urgent", "priority": "high", "light": True})
        p["tool_input"].update({"justification": "urgent", "light": True})
        assert _enveloped(guard.check)(p) is not None


class TestChainIntegration:
    def _eval(self, payload):
        from coordinator_core.bash_guards import dispatch

        out = dispatch.evaluate_payload_json(json.dumps(payload))
        if out is None:
            return "allow", out
        return out.get("hookSpecificOutput", {}).get("permissionDecision"), out

    @pytest.fixture(autouse=True)
    def _isolated_sentinels(self, tmp_path, monkeypatch):
        monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path / "unlock-home"))
        (tmp_path / "unlock-home").mkdir(exist_ok=True)

    @pytest.fixture()
    def strict(self, monkeypatch):
        """The blocking behaviour the report-only flip restores."""
        from coordinator_core import machine_profile

        real = machine_profile.guard_level
        monkeypatch.setattr(
            machine_profile, "guard_level", lambda name: "strict" if name == GUARD_NAME else real(name)
        )

    def _starved_build(self, session_id, tmp_path, host):
        """An EM main-thread build on a box under its RAM floor: only this guard denies it."""
        host.avail = 1
        return {
            "tool_name": "Bash",
            "session_id": session_id,
            "cwd": str(tmp_path),
            "pid": CALLER.pid,
            "tool_input": {"command": "pnpm build"},
        }

    def test_chain_denies_a_starved_build_naming_the_gate(self, tmp_path, host, strict):
        decision, out = self._eval(self._starved_build("sess-chain-1", tmp_path, host))
        assert decision == "deny"
        assert GUARD_NAME in out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_a_dr260_sentinel_clears_exactly_one_deny(self, tmp_path, host, strict):
        from coordinator_core.session import guard_unlock_sentinel as gus

        sentinel = gus.sentinel_path("sess-chain-2", GUARD_NAME)
        sentinel.write_text("", encoding="utf-8")
        payload = self._starved_build("sess-chain-2", tmp_path, host)
        first, _ = self._eval(payload)
        assert first == "allow" and not sentinel.exists()
        second, out = self._eval(payload)
        assert second == "deny"
        assert GUARD_NAME in out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_default_level_denies_and_logs_the_deny(self, tmp_path, host):
        decision, out = self._eval(self._starved_build("sess-chain-3", tmp_path, host))
        assert decision == "deny" and GUARD_NAME in out["hookSpecificOutput"]["permissionDecisionReason"]
        assert [line["kind"] for line in _log_lines(tmp_path)] == ["ram-floor"]


class TestDenyTextRegister:
    def _reasons(self, host):
        out = []
        out.append(_enveloped(guard.check)(_payload("tsc --noEmit", agent_id="d", agent_type="general-purpose")))
        host.avail = 900
        out.append(_enveloped(guard.check)(_payload("pnpm build")))
        host.trusted = False
        out.append(_enveloped(guard.check)(_payload("pnpm build")))
        host.trusted = True
        host.avail = 5000
        saved = host.config.pop(KEY_FREE_RAM_FLOOR_MB)
        out.append(_enveloped(guard.check)(_payload("pnpm build")))
        host.config[KEY_FREE_RAM_FLOOR_MB] = saved
        saved_cap = host.config.pop(KEY_SESSION_HEAVY_CAP)
        out.append(_enveloped(guard.check)(_payload("pnpm build")))
        host.config[KEY_SESSION_HEAVY_CAP] = saved_cap
        host.rows = None
        out.append(_enveloped(guard.check)(_payload("pnpm build")))
        return [_reason(o) for o in out]

    def test_every_deny_passes_the_message_register_lint(self, host):
        # The published engine tree omits message_register; the lint runs in the authoring repo.
        lint_message = pytest.importorskip("coordinator_core.message_register.register").lint_message

        reasons = self._reasons(host)
        assert len(reasons) == 6 and all(reasons)
        findings = [f for text in reasons for f in lint_message(text, site=GUARD_NAME)]
        assert findings == []

    def test_the_cap_advisory_passes_the_message_register_lint(self, host):
        lint_message = pytest.importorskip("coordinator_core.message_register.register").lint_message

        host.rows = TestSessionCapLeg()._heavy_rows(2)
        text = _enveloped(guard.check)(_payload("pnpm build"))["hookSpecificOutput"]["additionalContext"]
        assert [f for f in lint_message(text, site=GUARD_NAME)] == []

    def test_no_deny_carries_an_override_key(self, host):
        for text in self._reasons(host):
            assert "COORDINATOR_" not in text


class TestRegistration:
    def test_roster_lists_a_fail_closed_confinement_deny_after_the_suite_guard(self):
        from coordinator_core.bash_guards.roster import guard_roster

        ids = [e.id for e in guard_roster()]
        (entry,) = [e for e in guard_roster() if e.id == GUARD_NAME]
        assert entry.band == "confinement-deny" and entry.fail_closed
        assert ids.index(GUARD_NAME) == ids.index("check-test-suite-invocation") + 1

    def test_module_declares_hard_deny_over_both_command_tools(self):
        assert guard.CLASS == "hard-deny"
        assert set(guard.MATCHERS) == {"Bash", "PowerShell"}


class TestNoThresholdLiterals:
    _MODULES = (
        "guard_heavy_command_admission.py",
        "_heavy_identity.py",
    )

    @pytest.mark.parametrize("name", _MODULES)
    def test_no_numeric_threshold_literal(self, name):
        tree = ast.parse((Path(guard.__file__).parent / name).read_text(encoding="utf-8"))
        exempt = {
            n.value.lineno
            for n in ast.walk(tree)
            if isinstance(n, ast.Assign)
            and any(
                isinstance(t, ast.Name)
                and t.id in {"_LOG_CMD_CHARS", "MAX_DENY_LOG_BYTES", "_DENY_LOG_LOCK_TIMEOUT"}
                for t in n.targets
            )
        }
        offenders = [
            (n.lineno, n.value)
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant)
            and isinstance(n.value, (int, float))
            and not isinstance(n.value, bool)
            and n.value not in (0, 1, -1)
            and n.lineno not in exempt
        ]
        assert offenders == []

    def test_no_spawn_api_in_the_guard_source(self):
        src = (Path(guard.__file__)).read_text(encoding="utf-8")
        for needle in ("os.system", "os.popen", "posix_spawn", "os.spawn"):
            assert needle not in src
        tree = ast.parse(src)
        users = [
            fn.name
            for fn in ast.walk(tree)
            if isinstance(fn, ast.FunctionDef)
            and any(isinstance(n, ast.Name) and n.id == "subprocess" for n in ast.walk(fn))
        ]
        assert users == []
        assert not [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))
                    and any(a.name.split(".")[0] == "subprocess" for a in getattr(n, "names", []))]


class TestWouldDenyLog:
    def test_every_deny_is_logged_with_leg_class_and_caller(self, host, tmp_path):
        _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="a1", agent_type="general-purpose"))
        (line,) = _log_lines(tmp_path)
        assert line["kind"] == "identity" and line["heavy_class"] == "typecheck"
        assert line["agent_type"] == "general-purpose" and line["command"] == "tsc --noEmit"
        assert line["pid_source"] == "payload" and line["caller_pid"] == CALLER.pid

    def test_an_admitted_call_logs_nothing(self, host, tmp_path):
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        assert _log_lines(tmp_path) == []

    def test_a_cap_advisory_logs_the_census_names(self, host, tmp_path):
        host.rows = TestSessionCapLeg()._heavy_rows(2)
        _enveloped(guard.check)(_payload("pnpm build"))
        (line,) = _log_lines(tmp_path)
        assert line["kind"] == "session-cap-warn" and line["census_heavy"] == ["node.exe", "node.exe"]

    def test_a_missing_payload_pid_is_recorded_as_the_guard_process(self, host, tmp_path):
        payload = _payload("pnpm build")
        del payload["pid"]
        _enveloped(guard.check)(payload)
        (line,) = _log_lines(tmp_path)
        assert line["pid_source"] == "guard-process"

    def test_a_crash_is_logged_and_reraised(self, host, tmp_path, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("probe")

        monkeypatch.setattr(guard, "_ram_leg", boom)
        with pytest.raises(RuntimeError):
            _enveloped(guard.check)(_payload("pnpm build"))
        (line,) = _log_lines(tmp_path)
        assert line["kind"] == "crash" and "probe" in line["reason"]


class TestRunawayWorkerAdvisory:
    def test_a_worker_over_the_ceiling_is_flagged_and_still_admitted(self, host, tmp_path):
        host.rows = TestSessionCapLeg()._heavy_rows(1)
        host.config[KEY_WORKER_RSS_CEILING_MB] = "4096"
        host.working_sets = {300: 8800}
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        (line,) = _log_lines(tmp_path)
        assert line["kind"] == "worker-rss" and "300" in line["reason"] and "8800" in line["reason"]

    def test_a_tree_of_small_children_over_the_ceiling_is_flagged_once_per_root(self, host, tmp_path):
        root = ProcRow(pid=300, ppid=TOOL.pid, ctime=30, name="node.exe")
        kids = [ProcRow(pid=400 + i, ppid=300, ctime=31 + i, name="chrome.exe") for i in range(21)]
        host.rows = [CLAUDE, TOOL, CALLER, root] + kids
        host.config[KEY_WORKER_RSS_CEILING_MB] = "4000"
        host.working_sets = {300: 300, **{k.pid: 400 for k in kids}}
        host.working_sets.pop(405)
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        (line,) = _log_lines(tmp_path)
        assert line["kind"] == "worker-rss"
        assert "root pid 300" in line["reason"] and "21 processes" in line["reason"]
        assert "8300 MB" in line["reason"] and "1 unreadable" in line["reason"]

    def test_a_heavy_child_is_summed_once(self, host, tmp_path):
        root = ProcRow(pid=300, ppid=TOOL.pid, ctime=30, name="node.exe")
        child = ProcRow(pid=301, ppid=300, ctime=31, name="node.exe")
        host.rows = [CLAUDE, TOOL, CALLER, root, child]
        host.config[KEY_WORKER_RSS_CEILING_MB] = "1000"
        host.working_sets = {300: 600, 301: 600}
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        (line,) = _log_lines(tmp_path)
        assert "2 processes" in line["reason"] and "1200 MB" in line["reason"]

    def test_no_ceiling_configured_flags_nothing(self, host, tmp_path):
        host.rows = TestSessionCapLeg()._heavy_rows(1)
        host.working_sets = {300: 8800}
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        assert _log_lines(tmp_path) == []


class TestTypechecksShareTheBox:
    def test_a_running_python_script_is_never_named_as_the_typecheck(self, host, tmp_path, monkeypatch):
        sourcer = ProcRow(pid=310, ppid=TOOL.pid, ctime=25, name="python3")
        host.rows = [CLAUDE, TOOL, CALLER, sourcer]
        alive = {(CLAUDE.pid, CLAUDE.ctime), (TOOL.pid, TOOL.ctime), (sourcer.pid, sourcer.ctime)}
        monkeypatch.setattr(guard, "_primitives", lambda: _Prims(host.rows, alive_set=alive))
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        holders = {json.loads(p.read_text(encoding="utf-8"))["holder_pid"] for p in _lease_files(tmp_path)}
        assert sourcer.pid not in holders

    def test_a_running_typecheck_is_bound_and_a_second_one_is_admitted(self, host, tmp_path, monkeypatch):
        host.rows = [CLAUDE, TOOL, CALLER]
        alive = {(CLAUDE.pid, CLAUDE.ctime), (TOOL.pid, TOOL.ctime)}
        monkeypatch.setattr(guard, "_primitives", lambda: _Prims(host.rows, alive_set=alive))
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        tsc = ProcRow(pid=300, ppid=TOOL.pid, ctime=CALLER.ctime + 1, name="node.exe")
        host.rows = [CLAUDE, TOOL, CALLER, tsc]
        alive.add((tsc.pid, tsc.ctime))
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        holders = {json.loads(p.read_text(encoding="utf-8"))["holder_pid"] for p in _lease_files(tmp_path)}
        assert tsc.pid in holders

    def test_a_second_typecheck_is_refused_only_below_the_ram_floor(self, host, tmp_path, monkeypatch):
        tsc = ProcRow(pid=300, ppid=TOOL.pid, ctime=30, name="node.exe")
        host.rows = [CLAUDE, TOOL, CALLER, tsc]
        leases.write_lease(
            LeaseRecord(tsc.pid, tsc.ctime, CLAUDE.pid, CLAUDE.ctime, "typecheck", 0.0),
            tmp_path / "leases",
        )
        monkeypatch.setattr(
            guard, "_primitives", lambda: _Prims(host.rows, alive_set={(CLAUDE.pid, CLAUDE.ctime), (TOOL.pid, TOOL.ctime), (tsc.pid, tsc.ctime)})
        )
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        host.avail = 1
        assert "ram-floor" in _reason(_enveloped(guard.check)(_payload("tsc --noEmit")))

    def test_a_build_beside_a_running_typecheck_is_not_denied_for_it(self, host, tmp_path, monkeypatch):
        tsc = ProcRow(pid=300, ppid=TOOL.pid, ctime=30, name="node.exe")
        host.rows = [CLAUDE, TOOL, CALLER, tsc]
        leases.write_lease(
            LeaseRecord(tsc.pid, tsc.ctime, CLAUDE.pid, CLAUDE.ctime, "typecheck", 0.0),
            tmp_path / "leases",
        )
        monkeypatch.setattr(
            guard, "_primitives", lambda: _Prims(host.rows, alive_set={(CLAUDE.pid, CLAUDE.ctime), (TOOL.pid, TOOL.ctime), (tsc.pid, tsc.ctime)})
        )
        assert _enveloped(guard.check)(_payload("pnpm build")) is None


class TestVitestWorkerCap:
    def test_capped_vitest_is_admitted_for_a_subagent_without_any_leg(self, host, tmp_path):
        host.config[KEY_VITEST_MAX_WORKERS] = "4"
        out = _enveloped(guard.check)(
            _payload("vitest run a.test.ts --maxWorkers=2", agent_id="a1", agent_type="general-purpose", cwd=tmp_path)
        )
        assert out is None

    def test_uncapped_scoped_vitest_from_a_subagent_is_identity_denied(self, host, tmp_path):
        host.config[KEY_VITEST_MAX_WORKERS] = "4"
        out = _enveloped(guard.check)(_payload("vitest run a.test.ts", agent_id="a1", agent_type="general-purpose", cwd=tmp_path))
        assert "identity" in _reason(out)


def test_an_unlisted_subagent_never_pays_for_the_workflow_run_lookup(host, monkeypatch):
    def lookup(payload):
        raise AssertionError("workflow-run lookup reached for an unlisted caller")

    monkeypatch.setattr(guard, "_workflow_runs_of", lookup)
    out = _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="a1", agent_type="general-purpose"))
    assert "not on the heavy-command allow-list" in _reason(out)


class TestWorkflowSpawnSignal:
    """The run is read off where the subagent's own transcript lives, never off session records."""

    def _session(self, tmp_path):
        transcript = tmp_path / "proj" / "sess-1.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("", encoding="utf-8")
        return transcript, tmp_path / "proj" / "sess-1" / "subagents"

    def test_an_agent_tool_dispatch_is_not_a_workflow_spawn(self, tmp_path):
        transcript, subagents = self._session(tmp_path)
        subagents.mkdir(parents=True)
        (subagents / "agent-a1.jsonl").write_text("", encoding="utf-8")
        assert guard._workflow_runs_of({"transcript_path": str(transcript), "agent_id": "a1"}) == []

    def test_a_workflow_agent_names_its_run(self, tmp_path):
        transcript, subagents = self._session(tmp_path)
        run = subagents / "workflows" / "wf_abc"
        run.mkdir(parents=True)
        (run / "agent-a2.jsonl").write_text("", encoding="utf-8")
        assert guard._workflow_runs_of({"transcript_path": str(transcript), "agent_id": "a2"}) == ["wf_abc"]

    def test_a_finished_run_elsewhere_in_the_session_does_not_taint_a_dispatch(self, tmp_path):
        transcript, subagents = self._session(tmp_path)
        (subagents / "workflows" / "wf_old").mkdir(parents=True)
        (subagents / "workflows" / "wf_old" / "agent-zz.jsonl").write_text("", encoding="utf-8")
        (subagents / "agent-a1.jsonl").write_text("", encoding="utf-8")
        assert guard._workflow_runs_of({"transcript_path": str(transcript), "agent_id": "a1"}) == []

    def test_a_verifier_row_logs_its_run_from_the_parent_session_transcript(self, tmp_path):
        """The harness hands a subagent its parent session's transcript, so a path-only parse
        logged every verifier row with workflow_run null and no run could clear the flip gate."""
        transcript, subagents = self._session(tmp_path)
        run = subagents / "workflows" / "wf_real"
        run.mkdir(parents=True)
        (run / "agent-a3.jsonl").write_text("", encoding="utf-8")
        payload = {"transcript_path": str(transcript), "agent_id": "a3"}
        assert guard._logged_run(dict(payload, agent_type="coordinator:test-runner")) == "wf_real"
        assert guard._logged_run(dict(payload, agent_type="coordinator:executor")) is None

    def test_a_transcript_in_neither_place_fails_closed(self, tmp_path):
        transcript, _ = self._session(tmp_path)
        assert guard._workflow_runs_of({"transcript_path": str(transcript), "agent_id": "a9"}) == ["unresolved"]

    @pytest.mark.parametrize("agent_id", ["../x", "a/b", "", None])
    def test_an_unsafe_or_missing_agent_id_fails_closed(self, tmp_path, agent_id):
        transcript, _ = self._session(tmp_path)
        assert guard._workflow_runs_of({"transcript_path": str(transcript), "agent_id": agent_id}) == ["unresolved"]

    def test_a_subagent_shaped_transcript_path_is_read_directly(self):
        own = "C:/u/.claude/projects/p/s/subagents/workflows/wf_9/agent-a3.jsonl"
        assert guard._workflow_runs_of({"transcript_path": own, "agent_id": "a3"}) == ["wf_9"]
        own = "C:/u/.claude/projects/p/s/subagents/agent-a3.jsonl"
        assert guard._workflow_runs_of({"transcript_path": own, "agent_id": "a3"}) == []


class TestForwardedCallerPid:
    """The warm server binds the door's pid as CLAUDE_PID per request; the guard anchors on it."""

    def _no_pid(self, command="tsc --noEmit"):
        p = _payload(command)
        p.pop("pid", None)
        return p

    def test_the_forwarded_pid_anchors_the_session(self, host, monkeypatch):
        monkeypatch.setenv("CLAUDE_PID", str(CALLER.pid))
        assert _enveloped(guard.check)(self._no_pid()) is None

    def test_a_payload_pid_wins_over_the_forwarded_one(self, host, monkeypatch):
        monkeypatch.setenv("CLAUDE_PID", "999999")
        assert guard._pid_and_source(_payload("tsc")) == (CALLER.pid, "payload")

    def test_no_forwarded_pid_admits_and_logs_unattributed(self, host, monkeypatch, tmp_path):
        assert guard._pid_and_source(self._no_pid())[1] == "guard-process"
        assert _enveloped(guard.check)(self._no_pid("python -m pytest -q tests")) is None
        line = _log_lines(tmp_path)[-1]
        assert line["kind"] == "session-cap-unattributed" and line["pid_source"] == "guard-process"

    def test_a_pid_with_no_session_ancestor_still_denies(self, host, monkeypatch):
        monkeypatch.setenv("CLAUDE_PID", "999999")
        out = _enveloped(guard.check)(self._no_pid())
        assert out is not None and "no session anchor" in _reason(out)

    @pytest.mark.parametrize("raw", ["", "abc", "-5", "12x"])
    def test_a_malformed_forwarded_pid_is_ignored(self, host, monkeypatch, raw):
        monkeypatch.setenv("CLAUDE_PID", raw)
        assert guard._pid_and_source(self._no_pid())[1] == "guard-process"

    def test_the_log_names_the_forwarded_source(self, host, monkeypatch, tmp_path):
        monkeypatch.setenv("CLAUDE_PID", str(CALLER.pid))
        host.config = dict(host.config, **{KEY_FREE_RAM_FLOOR_MB: "999999"})
        _enveloped(guard.check)(self._no_pid("pnpm build"))
        assert _log_lines(tmp_path)[-1]["pid_source"] == "caller-env"


class TestExecutorCarveOut:
    """Group EM ruling 2026-10-10: limit what agents run, not who they are."""

    EXEC = {"agent_id": "deadbeef0123", "agent_type": "coordinator:executor"}

    def test_an_executor_noemit_tsc_is_admitted(self, host):
        assert _enveloped(guard.check)(_payload("pnpm exec tsc --noEmit", **self.EXEC)) is None

    @pytest.mark.parametrize("cmd", ["tsc", "tsc --noEmit --watch", "pnpm typecheck", "pnpm build", "tsc --noEmit; pnpm build"])
    def test_an_executor_running_anything_else_heavy_is_denied(self, host, cmd):
        out = _enveloped(guard.check)(_payload(cmd, **self.EXEC))
        assert out is not None and "identity" in _reason(out)

    def test_the_carve_out_is_the_executor_only(self, host):
        out = _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123", agent_type="general-purpose"))
        assert out is not None and "identity" in _reason(out)

    def test_an_executor_tsc_is_still_bounded_by_the_ram_floor(self, host):
        host.avail = 1
        assert "ram-floor" in _reason(_enveloped(guard.check)(_payload("tsc --noEmit", **self.EXEC)))

    def test_any_subagent_may_run_a_capped_file_scoped_vitest(self, host):
        host.config = dict(host.config, **{KEY_VITEST_MAX_WORKERS: "4"})
        cmd = "pnpm vitest run src/a.test.ts --maxWorkers=2"
        assert _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="general-purpose")) is None

    def test_an_unscoped_capped_vitest_from_a_subagent_stays_denied(self, host):
        host.config = dict(host.config, **{KEY_VITEST_MAX_WORKERS: "4"})
        out = _enveloped(guard.check)(_payload("pnpm vitest run --maxWorkers=2", agent_id="deadbeef0123", agent_type="general-purpose"))
        assert out is not None and "identity" in _reason(out)

    def test_an_executor_scoped_vitest_and_noemit_tsc_together_are_admitted(self, host):
        host.config = dict(host.config, **{KEY_VITEST_MAX_WORKERS: "4"})
        cmd = "pnpm vitest run a.test.ts --maxWorkers=1 2>&1 | tail -5; pnpm exec tsc --noEmit"
        assert _enveloped(guard.check)(_payload(cmd, **self.EXEC)) is None


class TestVerifierCarveOut:
    """Group EM ruling 2026-10-10: an execute run's test phase and judge verify inside the run."""

    @pytest.fixture(autouse=True)
    def _in_a_workflow(self, host, monkeypatch):
        host.config = dict(host.config, **{KEY_VITEST_MAX_WORKERS: "2"})
        monkeypatch.setattr(guard, "_workflow_runs_of", lambda payload: {"wf_test"})

    @pytest.mark.parametrize("agent_type", ["coordinator:test-runner", "coordinator:exit-criterion-judge"])
    @pytest.mark.parametrize("cmd", [
        "pnpm exec vitest run --project ddct packages/ddct/test/names --maxWorkers=2",
        "pnpm exec tsc --noEmit -p .",
        "npx jest --maxWorkers=2",
    ])
    def test_a_bounded_test_or_typecheck_run_is_admitted_inside_a_workflow(self, host, agent_type, cmd):
        assert _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type=agent_type)) is None

    @pytest.mark.parametrize("cmd", [
        "pnpm exec vitest run packages/ddct/test/names",
        "pnpm exec vitest run packages/ddct/test/names --maxWorkers=4",
        "pnpm vitest --maxWorkers=2",
        "npx jest",
        "tsc --noEmit --watch",
        "pnpm build",
        "pnpm exec tsc --noEmit; pnpm build",
    ])
    def test_an_uncapped_watch_or_build_run_stays_denied(self, host, cmd):
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:exit-criterion-judge"))
        assert out is not None and "identity" in _reason(out)

    def test_another_workflow_subagent_gains_nothing(self, host):
        out = _enveloped(guard.check)(_payload("pnpm exec tsc --noEmit -p .", agent_id="deadbeef0123", agent_type="general-purpose"))
        assert out is not None and "identity" in _reason(out)

    def test_an_admitted_verifier_and_a_denied_one_both_log_their_run(self, host, tmp_path):
        judge = {
            "agent_id": "deadbeef0123", "agent_type": "coordinator:exit-criterion-judge",
            "transcript_path": str(tmp_path / "s" / "subagents" / "workflows" / "wf_test" / "agent-deadbeef0123.jsonl"),
        }
        assert _enveloped(guard.check)(_payload("pnpm exec tsc --noEmit -p .", **judge)) is None
        assert _enveloped(guard.check)(_payload("pnpm exec vitest run test/a --maxWorkers=8", **judge)) is not None
        admitted, denied = _log_lines(tmp_path)[-2:]
        assert admitted["kind"] == guard.ADMITTED_VERIFIER and admitted["workflow_run"] == "wf_test"
        assert denied["kind"] == "identity" and denied["workflow_run"] == "wf_test"

    def test_the_ram_floor_still_bounds_a_verifier(self, host):
        host.avail = 1
        out = _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="deadbeef0123", agent_type="coordinator:test-runner"))
        assert "ram-floor" in _reason(out)


class TestOrphanAttribution:
    """Windows: a Git Bash command's tree is orphaned from launch; its lease claims it by launch mark."""

    def _orphan(self, root_pid, ctime):
        return [ProcRow(root_pid, 9999, ctime, "bash.exe"), ProcRow(root_pid + 1, root_pid, ctime + 1, "node.exe")]

    def _live(self, monkeypatch, host):
        from coordinator_core.bash_guards import _session_census as census_mod

        monkeypatch.setattr(guard, "_primitives", lambda: _Prims(host.rows, alive_set={(r.pid, r.ctime) for r in host.rows}))
        monkeypatch.setattr(census_mod, "command_line", lambda pid: "pnpm tsc")

    def _open(self, cls, launch):
        leases.write_lease(LeaseRecord(CLAUDE.pid, CLAUDE.ctime, CLAUDE.pid, CLAUDE.ctime, cls, time.time(), launch))

    def test_an_admitted_lease_carries_the_callers_launch_mark(self, host):
        assert _enveloped(guard.check)(_payload("pnpm build")) is None
        (rec,) = leases.live_leases()
        assert rec.launch_ctime == CALLER.ctime

    def test_claimed_orphans_count_toward_the_session_heavy_cap(self, host, monkeypatch):
        host.rows = [CLAUDE, TOOL, CALLER] + self._orphan(500, 22) + self._orphan(600, 23)
        self._live(monkeypatch, host)
        self._open("build", 20)
        self._open("build", 21)
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert out is not None and "holds 2 live heavy commands" in out["hookSpecificOutput"]["additionalContext"]
        assert {r.holder_pid for r in leases.live_leases()} == {500, 600, CLAUDE.pid}

    def test_a_claimed_orphan_chain_counts_once_beside_a_live_command(self, host, monkeypatch):
        chain = [ProcRow(500, 9999, 22, "bash.exe"), ProcRow(501, 500, 23, "pnpm.exe"), ProcRow(502, 501, 24, "node.exe")]
        host.rows = [CLAUDE, TOOL, CALLER] + chain
        self._live(monkeypatch, host)
        self._open("build", 20)
        assert _enveloped(guard.check)(_payload("pnpm build")) is None

    def test_a_second_typecheck_beside_a_claimed_orphan_is_admitted(self, host, monkeypatch):
        host.rows = [CLAUDE, TOOL, CALLER] + self._orphan(500, 22)
        self._live(monkeypatch, host)
        self._open("typecheck", 20)
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        assert 500 in {r.holder_pid for r in leases.live_leases()}

    def test_release_verb_frees_the_sessions_lease_and_a_later_typecheck_is_admitted(self, host, monkeypatch):
        host.rows = [CLAUDE, TOOL, CALLER] + self._orphan(500, 22)
        self._live(monkeypatch, host)
        self._open("typecheck", 20)
        assert guard.release_session_leases(_payload("x")) == 1
        assert leases.live_leases() == []
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None

    def test_an_unrelated_long_lived_process_is_not_charged_to_an_unmarked_lease(self, host, monkeypatch):
        server = [ProcRow(500, 9999, 12, "bash.exe"), ProcRow(501, 500, 13, "node.exe")]
        host.rows = [CLAUDE, TOOL, CALLER] + server
        self._live(monkeypatch, host)
        self._open("typecheck", 0)
        assert _enveloped(guard.check)(_payload("tsc --noEmit")) is None
        assert 500 not in {r.holder_pid for r in leases.live_leases()}
        assert 501 not in {r.holder_pid for r in leases.live_leases()}

    def test_an_orphan_created_before_the_launch_is_not_charged(self, host, monkeypatch):
        host.rows = [CLAUDE, TOOL, CALLER] + self._orphan(500, 18) + self._orphan(600, 19)
        self._live(monkeypatch, host)
        self._open("build", 20)
        self._open("build", 21)
        assert _enveloped(guard.check)(_payload("pnpm build")) is None


class TestFinishedLeaseRelease:
    """A test_tier lease whose command exited frees its reservation while the session lives."""

    def _lease(self, session, launch):
        leases.write_lease(LeaseRecord(session[0], session[1], session[0], session[1], "test_tier", time.time(), launch))

    def test_the_sessions_finished_lease_is_freed_and_another_sessions_stays(self, host):
        host.avail = 900
        host.rows = host.rows + [ProcRow(900, 1, 90, "claude.exe")]
        self._lease((CLAUDE.pid, CLAUDE.ctime), 5)  # launching shell (ctime 5) is gone
        self._lease((900, 90), 6)
        out = _enveloped(guard.check)(_payload("pnpm build"))
        assert out is not None and "ram-floor" in _reason(out)
        assert {r.session_pid for r in leases.live_leases()} == {900}

    def test_a_lease_whose_launching_shell_is_alive_is_kept(self, host):
        host.avail = 900
        host.rows = host.rows + [ProcRow(900, 1, 90, "claude.exe")]
        self._lease((CLAUDE.pid, CLAUDE.ctime), CALLER.ctime)
        self._lease((900, 90), 6)
        _enveloped(guard.check)(_payload("pnpm build"))
        assert {r.session_pid for r in leases.live_leases()} == {CLAUDE.pid, 900}


AGENT_TYPES = [
    "coordinator:executor",
    "coordinator:test-runner",
    "game-dev:staff-game-dev",
    "coordinator:staff-eng",
    "general-purpose",
]
SCRIPT = "python coordinator/tests/test_schema_version_pin.py --regen"
PYTHON_RUNS = [
    "python -I -c 'print(1)'",
    "python3 -I -c 'import json; print(json.dumps({}))'",
    "python -",
    "python - <<'EOF'\nimport os\nEOF",
    "cat x | python -",
    "python scripts/parse_pdf.py in.pdf",
    "python -m json.tool",
]
PYTEST_RUNS = [
    "python -m pytest coordinator_core/bash_guards/tests/test_host_probe.py",
    "python -m pytest coordinator_core/bash_guards/tests/test_host_probe.py::test_x",
    "pytest coordinator_core/bash_guards/tests/test_host_probe.py",
    "cd tools/x && pytest -q tests/test_a.py 2>&1 | tail -5",
    "python -m pytest a.py b.py",
    "python -m pytest -n 4 coordinator_core/bash_guards/tests/test_host_probe.py",
    "python -m pytest",
    "pytest coordinator_core",
]
SCOPED_TYPES = ("coordinator:test-runner", "coordinator:executor")
EXECUTOR_SCOPE_DENIED = [
    "python -m pytest -n 4 coordinator_core/bash_guards/tests/test_host_probe.py",
    "python -m pytest",
    "pytest coordinator_core",
]


class TestAgentPytestIsRefused:
    """A subagent other than the test-runner is refused every pytest shape: identity leg, no RAM
    read, no lease, one would-deny record."""

    @pytest.fixture(params=["agent-tool", "workflow"])
    def spawn(self, request, host, monkeypatch):
        runs = [] if request.param == "agent-tool" else ["wf_1"]
        monkeypatch.setattr(guard, "_workflow_runs_of", lambda payload: runs)

    @pytest.mark.parametrize("agent_type", [t for t in AGENT_TYPES if t not in SCOPED_TYPES])
    @pytest.mark.parametrize("cmd", PYTEST_RUNS)
    def test_pytest_is_denied(self, host, spawn, tmp_path, agent_type, cmd):
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type=agent_type))
        assert _is_deny(out) and "identity leg" in _reason(out)
        assert "coordinator:test-runner" in _reason(out)
        assert host.ram_reads == 0 and _lease_files(tmp_path) == []
        assert [r["kind"] for r in _log_lines(tmp_path)] == ["identity"]

    @pytest.mark.parametrize("cmd", EXECUTOR_SCOPE_DENIED)
    def test_an_executor_unscoped_pytest_is_denied_on_the_scope_leg(self, host, spawn, tmp_path, cmd):
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        assert _is_deny(out) and "scope leg" in _reason(out)
        assert host.ram_reads == 0 and _lease_files(tmp_path) == []
        assert [r["kind"] for r in _log_lines(tmp_path)] == ["scope"]

    @pytest.mark.parametrize("cmd", [c for c in PYTEST_RUNS if c not in EXECUTOR_SCOPE_DENIED])
    def test_an_executor_named_file_pytest_is_admitted(self, host, spawn, tmp_path, cmd):
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        assert not _is_deny(out)
        assert _lease_files(tmp_path) == []

    @pytest.mark.parametrize("cmd", PYTEST_RUNS)
    def test_pytest_is_denied_under_a_live_box_hold_too(self, host, spawn, monkeypatch, cmd):
        from coordinator_core.group_em.box_hold import Hold

        t = time.time()
        monkeypatch.setattr(guard, "_read_box_hold", lambda: Hold("sess-em", "swap", t, t + 600))
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:staff-eng"))
        assert _is_deny(out) and "identity leg" in _reason(out)

    @pytest.mark.parametrize("cmd", PYTEST_RUNS)
    def test_an_executor_pytest_under_a_live_box_hold_is_denied_on_the_scope_or_ceiling_leg(
        self, host, spawn, monkeypatch, cmd
    ):
        from coordinator_core.group_em.box_hold import Hold

        t = time.time()
        monkeypatch.setattr(guard, "_read_box_hold", lambda: Hold("sess-em", "swap", t, t + 600))
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        leg = "scope leg" if cmd in EXECUTOR_SCOPE_DENIED else "ceiling leg"
        assert _is_deny(out) and leg in _reason(out)

    def test_pytest_beside_python_is_still_refused(self, host, spawn):
        out = _enveloped(guard.check)(
            _payload("python x.py && python -m pytest a.py", agent_id="deadbeef0123", agent_type="coordinator:staff-eng")
        )
        assert _is_deny(out) and "identity leg" in _reason(out)

    def test_an_executor_pytest_beside_python_meets_the_scope_leg(self, host, spawn):
        out = _enveloped(guard.check)(
            _payload("python x.py && python -m pytest", agent_id="deadbeef0123", agent_type="coordinator:executor")
        )
        assert _is_deny(out) and "scope leg" in _reason(out)

    def test_the_main_thread_is_not_judged_by_the_agent_verdict(self, host):
        assert _enveloped(guard.check)(_payload("python -m pytest a.py")) is None


class TestTestRunnerVerdict:
    """The test-runner meets the shared verdict: touched files only, no workers, ceiling clear."""

    RUNNER = {"agent_id": "deadbeef0123", "agent_type": "coordinator:test-runner"}

    @pytest.fixture()
    def verdict_env(self, host, monkeypatch, tmp_path):
        from coordinator_core.bash_guards import _test_run_admission as adm

        touched = frozenset({adm._key("tests/test_a.py"), adm._key("tests/test_b.py")})
        state = {"ceiling": None}
        monkeypatch.setattr(adm, "_git_root", lambda cwd: str(tmp_path))
        monkeypatch.setattr(adm, "_read_touched", lambda payload, root: (touched, False))
        monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: state["ceiling"])
        return state

    def _run(self, cmd, tmp_path):
        return _enveloped(guard.check)(_payload(cmd, cwd=tmp_path, **self.RUNNER))

    def test_a_touched_file_run_is_admitted_and_logged(self, host, verdict_env, tmp_path):
        assert self._run("python -m pytest -q tests/test_a.py::test_x tests/test_b.py", tmp_path) is None
        assert [r["kind"] for r in _log_lines(tmp_path)] == [guard.PYTHON_ADMITTED]
        assert host.ram_reads == 0 and _lease_files(tmp_path) == []

    def test_an_admitted_run_does_not_meet_the_heavy_identity_leg(self, host, verdict_env, tmp_path):
        host.avail = 1
        assert self._run("pytest tests/test_a.py", tmp_path) is None

    def test_an_untouched_target_is_admitted(self, host, verdict_env, tmp_path):
        # A target missing from the touch record is recoverable work: advisory, never a deny.
        assert not _is_deny(self._run("python -m pytest tests/test_other.py", tmp_path))

    @pytest.mark.parametrize("cmd", [
        "python -m pytest tests",
        "python -m pytest",
        "python -m pytest -k foo",
        "python -m pytest -n 4 tests/test_a.py",
        "python -m pytest -n auto tests/test_a.py",
    ])
    def test_an_out_of_scope_run_is_denied_on_the_scope_leg(self, host, verdict_env, tmp_path, cmd):
        out = self._run(cmd, tmp_path)
        assert _is_deny(out) and "scope leg" in _reason(out)
        assert [r["kind"] for r in _log_lines(tmp_path)] == ["scope"]

    def test_a_serial_worker_flag_of_zero_is_admitted(self, host, verdict_env, tmp_path):
        assert self._run("python -m pytest -n 0 tests/test_a.py", tmp_path) is None

    def test_a_run_over_the_ceiling_is_denied_on_the_ceiling_leg(self, host, verdict_env, tmp_path):
        verdict_env["ceiling"] = "640 MB available, below the 1000 MB floor"
        out = self._run("python -m pytest tests/test_a.py", tmp_path)
        assert _is_deny(out) and "ceiling leg" in _reason(out) and "640 MB" in _reason(out)
        assert [r["kind"] for r in _log_lines(tmp_path)] == ["ceiling"]


class TestAgentPythonIsNeverDenied:
    """Every plain python form from every agent type is admitted: no deny, no RAM read, no lease."""

    @pytest.fixture(params=["agent-tool", "workflow"])
    def spawn(self, request, host, monkeypatch):
        runs = [] if request.param == "agent-tool" else ["wf_1"]
        monkeypatch.setattr(guard, "_workflow_runs_of", lambda payload: runs)

    @pytest.mark.parametrize("agent_type", AGENT_TYPES)
    @pytest.mark.parametrize("cmd", PYTHON_RUNS + [SCRIPT])
    def test_python_is_admitted(self, host, spawn, tmp_path, agent_type, cmd):
        host.avail = 1
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type=agent_type))
        assert not _is_deny(out)
        assert host.ram_reads == 0 and _lease_files(tmp_path) == []

    @pytest.mark.parametrize("cmd", PYTHON_RUNS)
    def test_python_is_admitted_under_a_live_box_hold(self, host, spawn, monkeypatch, cmd):
        from coordinator_core.group_em.box_hold import Hold

        t = time.time()
        monkeypatch.setattr(guard, "_read_box_hold", lambda: Hold("sess-em", "swap", t, t + 600))
        out = _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:executor"))
        assert not _is_deny(out)

    @pytest.mark.parametrize("cmd", ["python -I -c 'print(1)'", SCRIPT])
    def test_a_plain_python_run_draws_no_advisory(self, host, spawn, cmd):
        assert _enveloped(guard.check)(_payload(cmd, agent_id="deadbeef0123", agent_type="coordinator:executor")) is None

    def test_an_unreadable_hold_record_does_not_deny_python(self, host, spawn, monkeypatch):
        def boom():
            raise OSError("locked")

        monkeypatch.setattr(guard, "_read_box_hold", boom)
        out = _enveloped(guard.check)(
            _payload("python -I -c 'print(1)'", agent_id="deadbeef0123", agent_type="coordinator:test-runner")
        )
        assert not _is_deny(out)

    def test_python_beside_a_typecheck_still_meets_the_gates(self, host, spawn):
        out = _enveloped(guard.check)(
            _payload("python x.py && tsc --noEmit -p a; pnpm build", agent_id="deadbeef0123", agent_type="general-purpose")
        )
        assert _is_deny(out) and "identity" in _reason(out)

    def test_the_main_thread_keeps_its_ram_leg(self, host):
        host.avail = 1
        out = _enveloped(guard.check)(_payload("python -m pytest -n 4 a.py"))
        assert _is_deny(out) and "ram-floor" in _reason(out)

    def test_an_agent_python_run_is_logged(self, host, tmp_path):
        _enveloped(guard.check)(
            _payload(TestOverlayPythonCli.CMD, agent_id="deadbeef0123", agent_type="coordinator:executor")
        )
        assert [r["kind"] for r in _log_lines(tmp_path)] == [guard.PYTHON_ADMITTED]


class TestMainThreadProbe:
    @pytest.mark.parametrize("cmd", ["python -", "python3 -c 'print(1)'", "cat x | python -"])
    def test_the_main_thread_probe_keeps_its_light_verdict(self, host, cmd):
        assert _enveloped(guard.check)(_payload(cmd)) is None
        assert host.ram_reads == 0

    def test_an_unreadable_hold_record_still_raises_for_the_main_thread(self, host, monkeypatch):
        def boom():
            raise OSError("locked")

        monkeypatch.setattr(guard, "_read_box_hold", boom)
        cmd = "python -m pytest coordinator_core/bash_guards/tests/test_host_probe.py::test_x"
        with pytest.raises(OSError):
            _enveloped(guard.check)(_payload(cmd))


_REAL_WORKFLOW_RUNS = guard._workflow_runs_of
_NODE = "coordinator_core/frontmatter/tests/test_vendored_research_contract.py::test_vendored_versions"
_REGEN = "python coordinator/tests/test_schema_version_pin.py --regen"


class TestTargetedRunsInAWorkflow:
    """A literal node-id pytest run and a non-pytest test-file script run are not heavy commands."""

    @pytest.fixture()
    def workflow(self, host, monkeypatch, tmp_path):
        monkeypatch.setattr(guard, "_workflow_runs_of", _REAL_WORKFLOW_RUNS)
        return str(tmp_path / "proj" / "sess" / "subagents" / "workflows" / "wf_f2bec66c" / "agent-deadbeef0123.jsonl")

    def _run(self, cmd, agent_type, transcript, cwd):
        payload = _payload(cmd, agent_id="deadbeef0123", agent_type=agent_type, transcript_path=transcript, cwd=cwd)
        return _enveloped(guard.check)(payload)

    @pytest.fixture()
    def touched(self, monkeypatch, tmp_path):
        from coordinator_core.bash_guards import _test_run_admission as adm

        node_file = _NODE.split("::", 1)[0]
        monkeypatch.setattr(adm, "_git_root", lambda cwd: str(tmp_path))
        monkeypatch.setattr(adm, "_read_touched", lambda payload, root: (frozenset({adm._key(node_file)}), False))
        monkeypatch.setattr(adm, "over_admit_ceiling", lambda payload: None)

    _FLAGS = [
        "-q",
        "-q --tb short",
        "-q --cov-report term",
        "-q --log-cli-level INFO",
        "-q --show-capture no",
        "-q --reruns 2",
        "-q --durations-min 1",
        "-q -p no:cacheprovider",
    ]

    @pytest.mark.parametrize("flags", _FLAGS)
    def test_a_touched_node_id_run_is_admitted_for_the_test_runner(self, workflow, touched, tmp_path, flags):
        assert self._run("python -m pytest %s %s" % (_NODE, flags), "coordinator:test-runner", workflow, tmp_path) is None

    @pytest.mark.parametrize("flags", _FLAGS)
    def test_a_literal_node_id_run_is_admitted_for_an_executor(self, workflow, touched, tmp_path, flags):
        assert self._run("python -m pytest %s %s" % (_NODE, flags), "coordinator:executor", workflow, tmp_path) is None

    @pytest.mark.parametrize("flags", _FLAGS)
    def test_a_literal_node_id_run_is_refused_for_a_non_scoped_agent(self, workflow, touched, tmp_path, flags):
        out = self._run("python -m pytest %s %s" % (_NODE, flags), "coordinator:staff-eng", workflow, tmp_path)
        assert _is_deny(out) and "identity leg" in _reason(out)

    @pytest.mark.parametrize("agent_type", ["coordinator:test-runner", "coordinator:executor"])
    def test_a_test_file_script_run_is_admitted(self, workflow, tmp_path, agent_type):
        assert self._run(_REGEN, agent_type, workflow, tmp_path) is None

    @pytest.mark.parametrize("cmd", [
        "python -m pytest",
        "python -m pytest -q --cov-report term",
        "python -m pytest coordinator_core/bash_guards/tests",
        "python -m pytest -q --reruns 2 coordinator_core",
    ])
    def test_an_unscoped_pytest_from_a_workflow_test_runner_is_denied(self, workflow, touched, tmp_path, cmd):
        out = self._run(cmd, "coordinator:test-runner", workflow, tmp_path)
        assert _is_deny(out) and "scope leg" in _reason(out)


_PLUGIN_BUILD = "scripts/build-plugin.ps1 -EngineVersion 5.8 -Plugins X"
_PLUGIN_FORMS = [
    "pwsh " + _PLUGIN_BUILD,
    "pwsh -NoProfile -ExecutionPolicy Bypass " + _PLUGIN_BUILD,
    "powershell " + _PLUGIN_BUILD,
    "pwsh -File " + _PLUGIN_BUILD,
    "bash -c 'pwsh " + _PLUGIN_BUILD + "'",
    "bash -lc 'pwsh " + _PLUGIN_BUILD + "'",
    "bash " + _PLUGIN_BUILD,
    "Start-Process pwsh " + _PLUGIN_BUILD,
    "Start-Process -FilePath pwsh -ArgumentList '-File','scripts/build-plugin.ps1'",
    "timeout 600 pwsh " + _PLUGIN_BUILD,
    "dotnet Engine/Binaries/DotNET/UnrealBuildTool/UnrealBuildTool.dll Foo Win64",
    "UnrealBuildTool.exe Foo Win64",
]
_LISTED = ["coordinator:staff-eng", "holodeck-control:ue-infra-engineer"]
_UNLISTED = ["coordinator:executor", "general-purpose"]


class TestPluginBuildIsRefusedToEveryDispatchedAgent:
    @pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
    @pytest.mark.parametrize("agent_type", _LISTED + _UNLISTED)
    @pytest.mark.parametrize("command", _PLUGIN_FORMS)
    def test_every_form_is_refused(self, host, tool, agent_type, command):
        out = _enveloped(guard.check)(_payload(command, agent_id="a1", agent_type=agent_type, tool=tool))
        assert _is_deny(out) and "identity" in _reason(out)
        assert host.ram_reads == 0

    def test_the_exact_reported_command_is_denied_through_the_whole_chain(self, host, tmp_path):
        from coordinator_core.bash_guards import dispatch

        payload = _payload(
            "pwsh scripts/build-plugin.ps1 -EngineVersion 5.8 -Plugins X",
            agent_id="a0123456789abcdef", agent_type="coordinator:staff-eng", cwd=tmp_path,
        )
        out = dispatch.evaluate_payload_json(json.dumps(payload))
        assert out is not None and out["hookSpecificOutput"]["permissionDecision"] == "deny"
        payload.pop("agent_id")
        payload.pop("agent_type")
        out = dispatch.evaluate_payload_json(json.dumps(payload))
        assert out is None or out["hookSpecificOutput"].get("permissionDecision") != "deny"

    @pytest.mark.parametrize("command", _PLUGIN_FORMS)
    def test_a_dispatched_caller_classifies_every_form_as_ue(self, command):
        from coordinator_core.bash_guards._heavy_admission_contract import HeavyClass
        from coordinator_core.bash_guards._heavy_command_class import classify

        assert classify(command, None, None, dispatched=True).heavy_class is HeavyClass.UE

    @pytest.mark.parametrize(
        "command",
        [
            "pwsh " + _PLUGIN_BUILD,
            "pwsh -NoProfile -ExecutionPolicy Bypass " + _PLUGIN_BUILD,
            "bash -lc 'pwsh " + _PLUGIN_BUILD + "'",
            "Start-Process pwsh " + _PLUGIN_BUILD,
            "timeout 600 pwsh " + _PLUGIN_BUILD,
        ],
    )
    def test_the_main_thread_class_of_a_newly_recognised_form_stays_light(self, command):
        from coordinator_core.bash_guards._heavy_command_class import classify

        assert classify(command, None, None).heavy_class is None

    def test_a_newly_recognised_form_gains_no_main_thread_leg(self, host, tmp_path):
        host.avail = 1
        assert _enveloped(guard.check)(_payload("pwsh " + _PLUGIN_BUILD)) is None
        assert _lease_files(tmp_path) == []

    def test_a_form_recognised_today_keeps_the_main_thread_legs(self, host):
        host.avail = 1
        out = _enveloped(guard.check)(_payload("pwsh -File " + _PLUGIN_BUILD))
        assert out is not None and "ram-floor" in _reason(out)

    @pytest.mark.parametrize("agent_type", _LISTED)
    def test_a_listed_type_keeps_its_other_heavy_commands(self, host, agent_type):
        assert _enveloped(guard.check)(_payload("tsc --noEmit", agent_id="a1", agent_type=agent_type)) is None

    @pytest.mark.parametrize(
        "command",
        [
            "grep -n UnrealBuildTool foo.txt",
            "git log -- scripts/build-plugin.ps1",
            "cat scripts/build-plugin.ps1",
            "Get-Content scripts/build-plugin.ps1",
            "pwsh other.ps1 build-plugin.ps1",
        ],
    )
    @pytest.mark.parametrize("agent_type", _LISTED + _UNLISTED)
    def test_a_mention_stays_allowed(self, host, agent_type, command):
        assert _enveloped(guard.check)(_payload(command, agent_id="a1", agent_type=agent_type)) is None

    def test_the_operator_identity_override_still_applies_and_is_logged(self, host, tmp_path):
        (tmp_path / ".git").mkdir()
        key = OVERRIDE_KEYS["identity"]
        out = _enveloped(guard.check)(
            _payload(
                "pwsh " + _PLUGIN_BUILD, agent_id="a1", agent_type="coordinator:staff-eng",
                env={key: "1"}, cwd=tmp_path,
            )
        )
        assert not _is_deny(out) or "identity" not in _reason(out)
        logs = list(hub_for_common(tmp_path / ".git").rglob("overrides.log"))
        assert key in "".join(p.read_text(encoding="utf-8") for p in logs)


_REAL_READ_CONFIG = guard._read_config


@pytest.mark.parametrize("value", [None, '""', '"bad"', "false", "0", "{}", "[]"])
def test_first_heavy_launch_derives_only_missing_keys_in_memory(host, tmp_path, monkeypatch, value):
    from coordinator_core.bash_guards import _heavy_admission_seed as seed

    monkeypatch.setattr(guard, "_read_config", _REAL_READ_CONFIG)
    monkeypatch.setattr(seed, "_host_total_mb", lambda: 32 * 1024)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    local = tmp_path / "registry.local.toml"
    if value is not None:
        local.write_text(f"[heavy_admission]\nfree_ram_floor_mb = {value}\n")
    host.avail = 64000
    out = _enveloped(guard.check)(_payload("pnpm build"))
    if value is None:
        assert out is None
        assert dict(guard._read_config()) == seed.derive_defaults(32 * 1024)
        host.avail = 1000
        assert _enveloped(guard.check)(_payload("pnpm build")) is not None
        assert not local.exists()
    else:
        assert "unconfigured" in _reason(out)
        assert local.read_text() == f"[heavy_admission]\nfree_ram_floor_mb = {value}\n"


@pytest.mark.parametrize("corrupt", [True, False])
def test_no_guessed_defaults_when_registry_or_total_is_unreadable(host, tmp_path, monkeypatch, corrupt):
    from coordinator_core.bash_guards import _heavy_admission_seed as seed

    monkeypatch.setattr(guard, "_read_config", _REAL_READ_CONFIG)
    monkeypatch.setattr(seed, "_host_total_mb", lambda: 64 * 1024 if corrupt else None)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    if corrupt:
        (tmp_path / "registry.local.toml").write_text("not = [")
    out = _enveloped(guard.check)(_payload("pnpm build"))
    assert "unconfigured" in _reason(out)


def test_missing_defaults_preserve_the_readers_table_precedence(host, tmp_path, monkeypatch):
    from coordinator_core import machine_resolver
    from coordinator_core.bash_guards import _heavy_admission_seed as seed

    monkeypatch.setattr(guard, "_read_config", _REAL_READ_CONFIG)
    monkeypatch.setattr(seed, "_host_total_mb", lambda: 32 * 1024)
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(tmp_path))
    data = '"heavy_admission.free_ram_floor_mb" = 1024\n[heavy_admission]\nfree_ram_floor_mb = "bad"\n'
    path = tmp_path / "registry.local.toml"
    path.write_text(data)
    key = "heavy_admission.free_ram_floor_mb"
    assert guard._read_config()[key] == machine_resolver.merged_flat_registry()[key] == "bad"
    assert "unconfigured" in _reason(_enveloped(guard.check)(_payload("pnpm build")))
    assert path.read_text() == data
