from __future__ import annotations

import os
import subprocess
import sys
import time
import types

import psutil
import pytest

from coordinator_core.testing import orphan_reaper
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def test_is_worker_true_when_workerinput_present() -> None:
    config = types.SimpleNamespace(workerinput={"workerid": "gw0"})
    assert orphan_reaper.is_worker(config) is True


def test_is_worker_false_for_controller() -> None:
    config = types.SimpleNamespace()
    assert orphan_reaper.is_worker(config) is False


def test_get_basetemp_returns_none_and_never_creates_when_unset() -> None:
    calls = []

    class _Factory:
        _basetemp = None

        def getbasetemp(self) -> str:
            calls.append("called")
            return "/should/not/be/created"

    config = types.SimpleNamespace(_tmp_path_factory=_Factory())
    assert orphan_reaper.get_basetemp(config) is None
    assert calls == []


def test_get_basetemp_returns_basetemp_when_set(tmp_path: Path) -> None:
    factory = types.SimpleNamespace(_basetemp=tmp_path)
    config = types.SimpleNamespace(_tmp_path_factory=factory)
    assert orphan_reaper.get_basetemp(config) == str(tmp_path)


def test_get_basetemp_none_when_no_factory() -> None:
    config = types.SimpleNamespace()
    assert orphan_reaper.get_basetemp(config) is None


@pytest.mark.parametrize(
    "path,basetemp,expected",
    [
        ("/tmp/pytest-2/foo", ("/", "tmp", "pytest-2"), True),
        ("/tmp/pytest-20/foo", ("/", "tmp", "pytest-2"), False),
        ("/tmp/pytest-2", ("/", "tmp", "pytest-2"), True),
        ("/tmp/other", ("/", "tmp", "pytest-2"), False),
        (None, ("/", "tmp", "pytest-2"), False),
        ("", ("/", "tmp", "pytest-2"), False),
    ],
)
def test_is_under_basetemp_path_component_boundary(path, basetemp, expected) -> None:
    basetemp = Path(*basetemp).parts
    assert orphan_reaper.is_under_basetemp(path, basetemp) is expected


def test_is_under_basetemp_empty_basetemp_parts_never_matches() -> None:
    assert orphan_reaper.is_under_basetemp("/anything", ()) is False


def test_collect_ancestor_pids_includes_parent() -> None:
    ancestors = orphan_reaper.collect_ancestor_pids(os.getpid())
    assert os.getppid() in ancestors


def test_collect_ancestor_pids_empty_when_psutil_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orphan_reaper, "psutil", None)
    assert orphan_reaper.collect_ancestor_pids(os.getpid()) == set()


def test_collect_ancestor_pids_fails_closed_on_psutil_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(orphan_reaper.psutil, "Process", _boom)
    with pytest.raises(psutil.Error):
        orphan_reaper.collect_ancestor_pids(os.getpid())


def test_find_orphans_propagates_ancestor_scan_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(pid):
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(orphan_reaper, "collect_ancestor_pids", _boom)
    with pytest.raises(psutil.Error):
        orphan_reaper.find_orphans("/tmp/pytest-1", os.getpid(), 0.0, None)


def test_end_leftovers_ends_nothing_when_ancestor_scan_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(pid):
        raise psutil.AccessDenied(pid)

    reaped_calls = []
    monkeypatch.setattr(orphan_reaper, "collect_ancestor_pids", _boom)
    monkeypatch.setattr(orphan_reaper, "reap_processes", lambda procs: reaped_calls.append(procs) or [])
    factory = types.SimpleNamespace(_basetemp="/tmp/pytest-1")
    session = types.SimpleNamespace(config=types.SimpleNamespace(_tmp_path_factory=factory))
    assert orphan_reaper.end_leftovers(session, ("MARK", "1")) == []
    assert reaped_calls == []


def test_find_orphans_empty_when_psutil_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orphan_reaper, "psutil", None)
    assert orphan_reaper.find_orphans("/tmp/pytest-1", os.getpid(), 0.0, None) == []


def test_reap_processes_empty_when_psutil_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orphan_reaper, "psutil", None)
    assert orphan_reaper.reap_processes([]) == []


class _StubbornProc:
    """Ignores terminate/kill with AccessDenied and never dies."""

    pid = 999_999_991

    def cmdline(self) -> list[str]:
        return ["stubborn"]

    def terminate(self):
        raise psutil.AccessDenied(self.pid)

    def kill(self):
        raise psutil.AccessDenied(self.pid)


def test_reap_processes_omits_procs_still_alive_after_kill(monkeypatch: pytest.MonkeyPatch) -> None:
    stubborn = _StubbornProc()
    monkeypatch.setattr(
        orphan_reaper.psutil, "wait_procs", lambda procs, timeout=None: ([], list(procs))
    )
    assert orphan_reaper.reap_processes([stubborn]) == []


def test_reap_processes_reports_only_confirmed_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Dies:
        pid = 999_999_992

        def cmdline(self) -> list[str]:
            return ["dies"]

        def terminate(self):
            pass

    dies, stubborn = _Dies(), _StubbornProc()

    def _wait(procs, timeout=None):
        if dies in procs:
            return [dies], [stubborn]
        return [], list(procs)

    monkeypatch.setattr(orphan_reaper.psutil, "wait_procs", _wait)
    assert orphan_reaper.reap_processes([dies, stubborn]) == [(dies.pid, ["dies"])]


def test_find_orphans_excludes_self_and_ancestors(monkeypatch: pytest.MonkeyPatch) -> None:
    own_pid = os.getpid()
    own_proc = psutil.Process(own_pid)
    basetemp = own_proc.cwd()

    monkeypatch.setattr(orphan_reaper, "collect_ancestor_pids", lambda pid: {os.getppid()})

    orphans = orphan_reaper.find_orphans(
        basetemp, own_pid, session_start_time=0.0, own_username=own_proc.username()
    )
    orphan_pids = {p.pid for p in orphans}
    assert own_pid not in orphan_pids
    assert os.getppid() not in orphan_pids


def test_find_orphans_prefilters_by_create_time(monkeypatch: pytest.MonkeyPatch) -> None:
    own_pid = os.getpid()
    own_proc = psutil.Process(own_pid)
    basetemp = own_proc.cwd()
    far_future = time.time() + 10_000

    orphans = orphan_reaper.find_orphans(
        basetemp, own_pid, session_start_time=far_future, own_username=own_proc.username()
    )
    assert orphans == []


def test_find_orphans_matches_by_cmdline_and_cwd_and_ignores_other_users(
    tmp_path: Path,
) -> None:
    base = tmp_path / "pytest-fakebase"
    base.mkdir()
    kwargs = {"cwd": str(base)}
    if sys.platform == "win32":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], **kwargs)
    try:
        own = psutil.Process()
        deadline = time.monotonic() + 10.0
        found = []
        while time.monotonic() < deadline:
            found = orphan_reaper.find_orphans(str(base), own.pid, 0.0, own.username())
            if proc.pid in {p.pid for p in found}:
                break
            time.sleep(0.1)
        assert proc.pid in {p.pid for p in found}
        assert orphan_reaper.find_orphans(str(base), own.pid, 0.0, "nobody-else") == []
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_find_orphans_process_time_under_brightline(tmp_path: Path) -> None:
    own = psutil.Process()
    best = None
    for _ in range(3):
        start = time.process_time()
        orphan_reaper.find_orphans(
            str(tmp_path / "pytest-none"), own.pid, own.create_time(), own.username()
        )
        elapsed_ms = (time.process_time() - start) * 1000.0
        best = elapsed_ms if best is None else min(best, elapsed_ms)
    assert best is not None and best < 500.0


def test_find_orphans_default_username_scan_stays_under_brightline(tmp_path: Path) -> None:
    own = psutil.Process()
    best = None
    for _ in range(3):
        start = time.process_time()
        orphan_reaper.find_orphans(str(tmp_path / "pytest-none"), own.pid, own.create_time(), None)
        elapsed_ms = (time.process_time() - start) * 1000.0
        best = elapsed_ms if best is None else min(best, elapsed_ms)
    assert best is not None and best < 500.0


@pytest.mark.skipif(sys.platform != "win32", reason="NtQuerySystemInformation is Windows-only")
def test_windows_start_times_match_psutil_for_own_process() -> None:
    starts = orphan_reaper._windows_start_times()
    assert starts is not None
    assert starts[os.getpid()] == pytest.approx(psutil.Process().create_time(), abs=0.01)


def test_newer_processes_excludes_pids_and_older_processes() -> None:
    own = psutil.Process()
    newer = orphan_reaper._newer_processes(0.0, set())
    assert own.pid in {p.pid for p in newer}
    assert own.pid not in {p.pid for p in orphan_reaper._newer_processes(0.0, {own.pid})}
    assert orphan_reaper._newer_processes(time.time() + 10_000, set()) == []


def test_end_leftovers_skips_workers_without_scanning(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(orphan_reaper, "get_basetemp", lambda config: pytest.fail("scanned"))
    config = types.SimpleNamespace(workerinput={"workerid": "gw0"})
    assert orphan_reaper.end_leftovers(types.SimpleNamespace(config=config)) == []


@pytest.mark.parametrize("config", [types.SimpleNamespace(), types.SimpleNamespace(_tmp_path_factory=types.SimpleNamespace(_basetemp=None))])
def test_end_leftovers_without_a_basetemp_or_mark_finds_nothing(config) -> None:
    assert orphan_reaper.end_leftovers(types.SimpleNamespace(config=config)) == []


def _sleeper(**kwargs) -> subprocess.Popen:
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
    time.sleep(0.2)
    return proc


@pytest.mark.parametrize("found_by", ["folder", "mark"])
def test_end_leftovers_ends_a_detached_process_and_names_its_test(tmp_path: Path, capsys, found_by) -> None:
    base = tmp_path / "pytest-fakebase"
    base.mkdir()
    env = {**os.environ, "THE_MARK": "abc", "PYTEST_CURRENT_TEST": "tests/test_x.py::test_starts_it (call)"}
    proc = _sleeper(env=env, cwd=str(base if found_by == "folder" else tmp_path))
    config = types.SimpleNamespace(_tmp_path_factory=types.SimpleNamespace(_basetemp=base))
    try:
        mark = ("THE_MARK", "abc" if found_by == "mark" else "")
        (line,) = orphan_reaper.end_leftovers(types.SimpleNamespace(config=config), mark)
        assert not psutil.pid_exists(proc.pid)
        assert "tests/test_x.py::test_starts_it" in line and f"pid={proc.pid} " in line
        assert line in capsys.readouterr().err
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_end_leftovers_leaves_a_process_of_another_session(tmp_path: Path) -> None:
    proc = _sleeper(env={**os.environ, "THE_MARK": "other"}, cwd=str(tmp_path))
    config = types.SimpleNamespace(_tmp_path_factory=types.SimpleNamespace(_basetemp=tmp_path / "none"))
    try:
        assert orphan_reaper.end_leftovers(types.SimpleNamespace(config=config), ("THE_MARK", "abc")) == []
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait(timeout=5)


def test_end_leftovers_lets_a_process_finish_by_itself(tmp_path: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(0.4)"], env={**os.environ, "THE_MARK": "abc"}, cwd=str(tmp_path)
    )
    config = types.SimpleNamespace(_tmp_path_factory=types.SimpleNamespace(_basetemp=tmp_path / "none"))
    try:
        assert orphan_reaper.end_leftovers(types.SimpleNamespace(config=config), ("THE_MARK", "abc")) == []
    finally:
        assert proc.wait(timeout=5) == 0
