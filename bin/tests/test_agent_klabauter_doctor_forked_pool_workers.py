"""
bin.tests.test_agent_klabauter_doctor_forked_pool_workers — resident warm-server
enumeration must not count the server's own dispatch-pool workers.

Linux-shaped defect. On POSIX ``ProcessPoolExecutor`` forks without re-exec, so
every dispatch-pool worker inherits the parent's cmdline byte-for-byte and
matches ``_WARM_SERVER_CMDLINE_SIGNATURE``. macOS and Windows default to
``spawn``, which re-execs with a different cmdline, so neither platform ever
saw it.

Observed on a Linux box with exactly one elected server: 31 "residents", which
exceeded ``_WARM_REACHABILITY_PROBE_CAP`` (16) and left ``agent-klabauter.warm.residency``
— a HARD-severity probe — permanently ``inconclusive``, unable to reach a
verdict at all. ``warm.generation`` separately multiplied one stale breadcrumb
into 31 stale-process warnings.

Drives the real ``psutil.process_iter`` seam with a fake module rather than
calling an internal helper, so these stay valid however the filter is factored
internally.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Optional

import pytest

_REPO_ROOT = Path(__file__).parent.parent.parent.resolve()
_BIN_PROBE = _REPO_ROOT / "bin" / "agent-klabauter-doctor-probe.py"

#: Must end with ``_WARM_SERVER_CMDLINE_SIGNATURE`` for a process to be matched.
#: Three ``.parent`` hops off this path is what the enumerator calls the engine
#: root, so the leading directory is the engine root under test.
_SERVER_SCRIPT = "/engine/coordinator_core/warm/server.py"


def _load_probe_module() -> Optional[ModuleType]:
    if not _BIN_PROBE.exists():
        return None
    key = "agent_klabauter_doctor_probe_forked_pool_workers_unit"
    spec = importlib.util.spec_from_file_location(key, _BIN_PROBE)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[key] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def probe_mod() -> ModuleType:
    mod = _load_probe_module()
    if mod is None:
        pytest.skip("bin/agent-klabauter-doctor-probe.py not importable here")
    return mod


class _FakePsutil:

    def __init__(self, procs: list[dict]) -> None:
        self._procs = procs

    def process_iter(self, _attrs):
        for info in self._procs:
            yield SimpleNamespace(info=dict(info))


def _proc(pid: int, ppid: int, script: str = _SERVER_SCRIPT) -> dict:
    return {"pid": pid, "ppid": ppid, "create_time": 1.0, "cmdline": ["python3", script]}


def _pids(servers: list[dict]) -> list[int]:
    return sorted(s["pid"] for s in servers)


def test_forked_pool_workers_are_dropped(probe_mod):
    procs = [_proc(4825, 1)] + [_proc(4882 + i, 4825) for i in range(30)]

    servers = probe_mod._enumerate_resident_warm_servers(_FakePsutil(procs))

    assert _pids(servers) == [4825]


def test_independent_servers_both_survive(probe_mod):
    servers = probe_mod._enumerate_resident_warm_servers(
        _FakePsutil([_proc(100, 1), _proc(200, 1)])
    )

    assert _pids(servers) == [100, 200]


def test_reparented_orphan_is_still_reported(probe_mod):
    servers = probe_mod._enumerate_resident_warm_servers(_FakePsutil([_proc(4882, 1)]))

    assert _pids(servers) == [4882]


def test_parent_outside_the_matched_set_is_kept(probe_mod):
    servers = probe_mod._enumerate_resident_warm_servers(_FakePsutil([_proc(300, 999)]))

    assert _pids(servers) == [300]


def test_non_matching_cmdlines_are_ignored(probe_mod):
    procs = [
        _proc(400, 1),
        _proc(401, 400, script="/engine/coordinator_core/warm/other.py"),
    ]

    servers = probe_mod._enumerate_resident_warm_servers(_FakePsutil(procs))

    assert _pids(servers) == [400]


def test_engine_root_is_derived_from_the_matched_path(probe_mod):
    servers = probe_mod._enumerate_resident_warm_servers(_FakePsutil([_proc(500, 1)]))

    assert [s["engine_root"] for s in servers] == [Path("/engine").resolve()]


def test_returned_entries_carry_the_documented_shape(probe_mod):
    servers = probe_mod._enumerate_resident_warm_servers(_FakePsutil([_proc(600, 1)]))

    assert set(servers[0]) == {"pid", "create_time", "engine_root"}


def test_no_matching_processes_enumerates_empty(probe_mod):
    servers = probe_mod._enumerate_resident_warm_servers(_FakePsutil([]))

    assert servers == []


class _PpidUnreadable(dict):

    def get(self, key, default=None):
        if key == "ppid":
            raise RuntimeError("psutil could not read ppid")
        return super().get(key, default)


def test_a_process_with_no_readable_ppid_is_kept(probe_mod):
    reported_none = dict(_proc(700, 1))
    reported_none["ppid"] = None
    raised = _PpidUnreadable(_proc(800, 1))

    servers = probe_mod._enumerate_resident_warm_servers(
        _FakePsutil([reported_none, raised])
    )

    assert _pids(servers) == [700, 800]


class _NamedProc:

    def __init__(self, pid: int, name: str, cmdline: list) -> None:
        self.info = {"pid": pid, "name": name}
        self._cmdline = cmdline

    def as_dict(self, attrs):
        if self.info["name"] and not self.info["name"].lower().startswith("python"):
            raise AssertionError(f"read {attrs} for non-Python {self.info['name']}")
        return {"ppid": 1, "create_time": 1.0, "cmdline": self._cmdline}


def test_only_python_processes_have_their_cmdline_read(probe_mod):
    procs = [
        _NamedProc(900, "node.exe", ["node", _SERVER_SCRIPT]),
        _NamedProc(901, "python.exe", ["python", _SERVER_SCRIPT]),
        _NamedProc(902, "", ["python3", _SERVER_SCRIPT]),
    ]
    fake = SimpleNamespace(process_iter=lambda _attrs: iter(procs))

    servers = probe_mod._enumerate_resident_warm_servers(fake)

    assert _pids(servers) == [901, 902]
