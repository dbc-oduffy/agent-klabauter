"""The warm server restores its CPU mask to the host/job/cpuset ceiling once at boot, never under an engine test pin."""

from __future__ import annotations

import ctypes
import inspect
import os
import sys
from unittest import mock

import pytest

from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.testing.nested_session_guard import PLUGIN_MODULE
from coordinator_core.warm import breadcrumb, client, hang_restart, server

CEILING = set(range(8))
NARROW = {0, 1}


def _unmarked(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment a detached production server receives: no test-only variable, no isolated runtime base.

    Called from the test body: pytest re-sets PYTEST_CURRENT_TEST at the start of the call phase.
    """
    clean = {k: v for k, v in os.environ.items() if not client.is_test_env_key(k) and k != breadcrumb.RUNTIME_BASE_ENV}
    monkeypatch.setattr(os, "environ", clean)


class _Linux:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, current=NARROW, ceiling=CEILING) -> None:
        _unmarked(monkeypatch)
        self.mask = set(current)
        self.sets: list[set[int]] = []
        monkeypatch.setattr(hang_restart.sys, "platform", "linux")
        monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(self.mask), raising=False)
        monkeypatch.setattr(os, "sched_setaffinity", self._set, raising=False)
        monkeypatch.setattr(hang_restart, "_linux_service_cpus", lambda: set(ceiling))
        monkeypatch.setattr(hang_restart, "_linux_set_every_thread", self._set_all)

    def _set(self, pid, cpus) -> None:
        self.mask = set(cpus)
        self.sets.append(set(cpus))

    def _set_all(self, cpus) -> None:
        self._set(0, cpus)


class _Windows:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, current=NARROW, ceiling=CEILING) -> None:
        _unmarked(monkeypatch)
        self.mask = set(current)
        self.sets: list[set[int]] = []
        monkeypatch.setattr(hang_restart.sys, "platform", "win32")
        monkeypatch.setattr(hang_restart, "_windows_service_cpus", lambda: set(ceiling))
        monkeypatch.setattr(hang_restart, "_windows_process_cpus", lambda: set(self.mask))
        monkeypatch.setattr(hang_restart, "_windows_set_process_cpus", self._set)

    def _set(self, cpus) -> None:
        self.mask = set(cpus)
        self.sets.append(set(cpus))


def _boot_through_run_guarded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "_raise_engine_priority", lambda: False)
    monkeypatch.setattr(server, "_engine_clone_root", lambda: "unused-root")
    monkeypatch.setattr(server.idle, "ladder_gone_tombstoned", lambda root: True)
    assert server._run_guarded() == 0


@pytest.mark.parametrize("host", [_Linux, _Windows])
def test_boot_through_run_guarded_restores_the_ceiling(monkeypatch, host) -> None:
    env = host(monkeypatch)
    spy = mock.Mock(wraps=hang_restart.apply_service_affinity)
    monkeypatch.setattr(hang_restart, "apply_service_affinity", spy)
    _boot_through_run_guarded(monkeypatch)
    assert env.mask == CEILING
    assert spy.call_count == 1


def test_boot_call_precedes_every_other_boot_step_after_priority() -> None:
    source = inspect.getsource(server._run_guarded)
    assert source.count("apply_service_affinity()") == 1
    assert source.index("_raise_engine_priority()") < source.index("apply_service_affinity()")
    assert source.index("apply_service_affinity()") < source.index("_engine_clone_root()")


@pytest.mark.parametrize("host", [_Linux, _Windows])
def test_mask_already_at_the_ceiling_is_left_alone(monkeypatch, host) -> None:
    env = host(monkeypatch, current=CEILING)
    hang_restart.apply_service_affinity()
    assert env.sets == []


@pytest.mark.parametrize("host", [_Linux, _Windows])
def test_a_ceiling_narrower_than_the_mask_never_widens_it(monkeypatch, host) -> None:
    env = host(monkeypatch, current={2, 3}, ceiling={2, 3})
    hang_restart.apply_service_affinity()
    assert env.sets == []


def test_windows_job_affinity_limit_bounds_the_ceiling(monkeypatch) -> None:
    class Basic(ctypes.Structure):
        _fields_ = [("LimitFlags", ctypes.c_uint32), ("Affinity", ctypes.c_size_t)]

    class Limits(ctypes.Structure):
        _fields_ = [("BasicLimitInformation", Basic)]

    def ceiling(job_mask: int, flags: int, groups: int = 1) -> set[int]:
        kernel = mock.MagicMock()
        kernel.GetActiveProcessorGroupCount.return_value = groups

        def affinity(handle, process_ref, system_ref):
            process_ref._obj.value = 0b11
            system_ref._obj.value = 0xFF
            return 1

        def in_job(handle, job, result_ref):
            result_ref._obj.value = 1
            return 1

        def query(job, kind, limits_ref, size, out):
            limits_ref._obj.BasicLimitInformation.LimitFlags = flags
            limits_ref._obj.BasicLimitInformation.Affinity = job_mask
            return 1

        kernel.GetProcessAffinityMask.side_effect = affinity
        kernel.IsProcessInJob.side_effect = in_job
        kernel.QueryInformationJobObject.side_effect = query
        monkeypatch.setattr("coordinator_core.diagnostics.contained_run._kernel32", kernel, raising=False)
        monkeypatch.setattr(
            "coordinator_core.diagnostics.contained_run._JOBOBJECT_EXTENDED_LIMIT_INFORMATION", Limits, raising=False
        )
        monkeypatch.setattr(
            "coordinator_core.diagnostics.contained_run.JobObjectExtendedLimitInformation", 9, raising=False
        )
        return hang_restart._windows_service_cpus()

    assert ceiling(0b00111100, 0x10) == {2, 3, 4, 5}
    assert ceiling(0b00111100, 0) == set(range(8))
    assert ceiling(0b00111100, 0x10, groups=2) == set()


def test_windows_failed_job_query_leaves_the_mask_unchanged(monkeypatch) -> None:
    env = _Windows(monkeypatch)
    monkeypatch.setattr(hang_restart, "_windows_service_cpus", lambda: set())
    hang_restart.apply_service_affinity()
    assert env.sets == []


def test_linux_applies_to_every_thread_of_the_process(monkeypatch) -> None:
    calls: list[tuple[int, set[int]]] = []
    real_listdir = os.listdir
    monkeypatch.setattr(os, "listdir", lambda p: ["10", "11"] if p == "/proc/self/task" else real_listdir(p))
    monkeypatch.setattr(os, "sched_setaffinity", lambda pid, cpus: calls.append((pid, set(cpus))), raising=False)
    hang_restart._linux_set_every_thread(CEILING)
    assert calls == [(10, CEILING), (11, CEILING)]


def test_macos_leaves_affinity_alone(monkeypatch) -> None:
    _unmarked(monkeypatch)
    monkeypatch.setattr(hang_restart.sys, "platform", "darwin")
    monkeypatch.delattr(os, "sched_setaffinity", raising=False)
    boom = mock.Mock(side_effect=AssertionError("no OS call on macOS"))
    monkeypatch.setattr(hang_restart, "_linux_service_cpus", boom)
    monkeypatch.setattr(hang_restart, "_windows_service_cpus", boom)
    hang_restart.apply_service_affinity()
    boom.assert_not_called()


@pytest.mark.parametrize("error", [OSError("denied"), ValueError("bad"), ImportError("no module"), AttributeError("x")])
def test_a_failed_os_call_leaves_boot_running(monkeypatch, error) -> None:
    _Linux(monkeypatch)
    monkeypatch.setattr(hang_restart, "_linux_service_cpus", mock.Mock(side_effect=error))
    _boot_through_run_guarded(monkeypatch)


def test_engine_spawned_pytest_marker_keeps_the_inherited_pin(monkeypatch) -> None:
    env = _Linux(monkeypatch)
    monkeypatch.setenv("PYTEST_ADDOPTS", f"-q -p {PLUGIN_MODULE}")
    hang_restart.apply_service_affinity()
    assert env.sets == []


def test_a_detached_server_a_test_spawned_keeps_the_pin_after_the_scrub(monkeypatch, tmp_path) -> None:
    """Built from `detached_spawn._child_env` + the server's own scrub, not a hand-set variable."""
    env = _Linux(monkeypatch)
    monkeypatch.setenv("PYTEST_ADDOPTS", f"-p {PLUGIN_MODULE}")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "t")
    monkeypatch.setenv(breadcrumb.RUNTIME_BASE_ENV, str(tmp_path / "rt"))
    received = detached_spawn._child_env(str(tmp_path))
    assert "PYTEST_ADDOPTS" not in received and "PYTEST_CURRENT_TEST" not in received
    monkeypatch.setattr(os, "environ", received)
    assert hang_restart.service_affinity_is_pinned_by_design()
    hang_restart.apply_service_affinity()
    assert env.sets == []


def test_a_production_server_environment_is_not_pinned_by_design(monkeypatch, tmp_path) -> None:
    env = _Linux(monkeypatch)
    received = detached_spawn._child_env(str(tmp_path))
    monkeypatch.setattr(os, "environ", received)
    assert not hang_restart.service_affinity_is_pinned_by_design()
    hang_restart.apply_service_affinity()
    assert env.mask == CEILING


def test_boot_never_imports_psutil(monkeypatch) -> None:
    _Linux(monkeypatch)
    monkeypatch.setitem(sys.modules, "psutil", None)
    hang_restart.apply_service_affinity()
