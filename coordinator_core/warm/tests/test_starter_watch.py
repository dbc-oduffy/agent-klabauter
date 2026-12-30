"""A warm process started for a test ends with that test, also when the test is killed."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import psutil
import pytest

from coordinator_core.benchmarks import isolated_clone, warm_pair_boot_process_time
from coordinator_core.warm import front_door, server, starter_watch, supervisor
from coordinator_core.win_portability import no_console_creationflags

_ROOT = Path(__file__).resolve().parents[3]
_LIFETIME_SECS = 120

#: Stands in for a warm entrypoint; its own lifetime bounds a failing test.
_SERVER = (
    "import os, sys, time; from coordinator_core.warm import starter_watch; starter_watch.end_with_starter();"
    f"open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep({_LIFETIME_SECS})"
)
_STARTER = (
    "import os, subprocess, sys, time; from coordinator_core.warm import starter_watch;"
    "from coordinator_core.win_portability import no_console_creationflags;"
    "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], start_new_session=True,"
    " env={**os.environ, **starter_watch.starter_env()}, **no_console_creationflags());"
    f"time.sleep({_LIFETIME_SECS})"
)


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


def _until(condition: Callable[[], bool], secs: float = 60.0) -> bool:
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


@pytest.mark.spawns_process
def test_a_detached_server_ends_when_its_starter_is_killed(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    starter = subprocess.Popen(
        [sys.executable, "-c", _STARTER, _SERVER, str(pidfile)],
        env={**os.environ, "PYTHONPATH": str(_ROOT)}, **no_console_creationflags(),
    )
    try:
        assert _until(lambda: pidfile.exists() and pidfile.read_text() != "")
        pid = int(pidfile.read_text())
        assert _alive(pid)
    finally:
        starter.kill()
        starter.wait(timeout=30)
    assert _until(lambda: not _alive(pid))


def test_a_starter_already_gone_stops_the_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(starter_watch.STARTER_ENV, f"{os.getpid()}:1.0")
    with pytest.raises(SystemExit) as stopped:
        starter_watch.end_with_starter()
    assert stopped.value.code == 0


@pytest.mark.parametrize("module", [server, supervisor, front_door])
def test_every_warm_entrypoint_watches_its_starter_first(module, monkeypatch: pytest.MonkeyPatch) -> None:
    class Asked(Exception):
        pass

    def asked() -> None:
        raise Asked

    monkeypatch.setattr(starter_watch, "end_with_starter", asked)
    with pytest.raises(Asked):
        module.main()


def test_without_the_variable_nothing_is_watched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(starter_watch.STARTER_ENV, raising=False)
    monkeypatch.setattr("coordinator_core.warm.foreign_hook_child.watch_server", lambda *_a: pytest.fail("watched"))
    starter_watch.end_with_starter()


def test_the_isolated_engine_starters_name_this_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(starter_watch.STARTER_ENV, raising=False)
    expected = starter_watch.starter_env()[starter_watch.STARTER_ENV]
    assert expected.startswith(f"{os.getpid()}:")
    assert isolated_clone.engine_env(tmp_path)[starter_watch.STARTER_ENV] == expected
    with warm_pair_boot_process_time.isolated_runtime(tmp_path):
        assert os.environ[starter_watch.STARTER_ENV] == expected
    assert starter_watch.STARTER_ENV not in os.environ


def test_a_test_with_its_own_runtime_base_ties_what_it_starts_to_pytest() -> None:
    assert os.environ[starter_watch.STARTER_ENV] == starter_watch.starter_env()[starter_watch.STARTER_ENV]
    assert os.environ[starter_watch.STARTER_ENV].startswith(f"{os.getpid()}:")


def test_a_process_does_not_watch_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(starter_watch.STARTER_ENV, starter_watch.starter_env()[starter_watch.STARTER_ENV])
    monkeypatch.setattr("coordinator_core.warm.foreign_hook_child.watch_server", lambda *_a: pytest.fail("watched"))
    starter_watch.end_with_starter()
