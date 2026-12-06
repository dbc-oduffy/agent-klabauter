"""A crowd of cold hook-run processes started together launches at most one warm server.

Each hook-run is the real entry point on a fresh runtime base and an isolated stamped engine clone; the
clone's server script is a recording shim, so a start that loses the election and exits still counts.
Teardown stops every process the crowd or the shim left under the clone and asserts none remain.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.warm_tier,
    pytest.mark.skipif(os.name == "nt", reason="the detached ask forks on POSIX only"),
]

_REPO = Path(__file__).resolve().parents[3]
_HOOK_RUN = _REPO / "coordinator" / "bin" / "hook-run.py"
_OP = "hooks.preuse_bash_dispatch"
_CROWD = 12
_SHIM_LIFETIME_SECS = 40

_RECORDING_SHIM = (
    "import os, sys, time\n"
    "fd = os.open(os.environ['C6_START_LOG'], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)\n"
    "os.write(fd, ('%d:%.3f\\n' % (os.getpid(), time.time())).encode())\n"
    "os.close(fd)\n"
    f"end = time.monotonic() + {_SHIM_LIFETIME_SECS}\n"
    "while time.monotonic() < end and not os.path.exists(os.environ['C6_STOP_FILE']):\n"
    "    time.sleep(0.1)\n"
)


def _payload(command: str) -> bytes:
    return json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    ).encode()


def _processes_under(root: Path) -> list:
    import psutil

    needle = str(root)
    found = []
    for proc in psutil.process_iter(["pid", "cmdline", "cwd"]):
        try:
            if proc.pid == os.getpid():
                continue
            cmd = " ".join(proc.info.get("cmdline") or [])
            cwd = proc.info.get("cwd") or ""
            if needle in cmd or cwd.startswith(needle):
                found.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return found


def _wait_until_none_remain(root: Path, stop_file: Path) -> list:
    """The shim exits on the stop file; no signal reaches a process outside the test's own tree."""
    stop_file.write_text("stop", encoding="utf-8")
    deadline = time.monotonic() + 20
    procs = _processes_under(root)
    while procs and time.monotonic() < deadline:
        time.sleep(0.2)
        procs = _processes_under(root)
    return procs


@pytest.fixture(scope="module")
def crowd_world():
    from coordinator_core.benchmarks import declare_benchmark_origin, isolated_clone

    declare_benchmark_origin()
    parent = isolated_clone.mkdtemp_for_clone(_REPO, prefix="c6crowd-")
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="c6rb-", dir="/tmp")))
    try:
        clone = parent / "clone"
        isolated_clone.clone_engine(_REPO, clone, entrypoint="hook-run")
        shim_link = Path("coordinator") / "lib" / "resolve-agent-klabauter"
        isolated_clone._link_tree(_REPO / shim_link, clone / shim_link)
        clone = clone.resolve()
        server_script = clone / "coordinator_core" / "warm" / "server.py"
        server_script.unlink()
        server_script.write_text(_RECORDING_SHIM, encoding="utf-8")
        settings = parent / "settings"
        settings.mkdir()
        log = parent / "starts.log"
        stop_file = parent / "stop"
        env = isolated_clone.engine_env(clone)
        env.pop("COORDINATOR_WARM_LISTENER_AUTOSTART", None)
        env.update(
            {
                "COORDINATOR_ENGINE_ROOT": str(clone),
                "COORDINATOR_SETTINGS_HOME": str(settings),
                "COORDINATOR_WARM_RUNTIME_BASE": str(base),
                "COORDINATOR_DOOR_STDIN_MODE": "hook",
                "C6_START_LOG": str(log),
                "C6_STOP_FILE": str(stop_file),
            }
        )
        env.pop("COORDINATOR_WARM_SERVER_AUTOSTART", None)
        yield clone, env, log, parent, base
    finally:
        try:
            leftovers = _wait_until_none_remain(parent, stop_file)
        finally:
            shutil.rmtree(base, ignore_errors=True)
            isolated_clone.rmtree_or_raise(parent, label="cold_hook_crowd")
    assert not leftovers, f"processes left running under the clone: {[p.pid for p in leftovers]}"


def _starts(log: Path) -> list:
    """Each start as `pid:epoch`, in order."""
    return log.read_text().split() if log.exists() else []


def _epoch(start: str) -> float:
    return float(start.split(":", 1)[1])


def _run_crowd(clone: Path, env: dict, parent: Path, size: int, *, settle: bool = True) -> None:
    """Fire `size` hook-run processes together; with `settle`, wait for every detached ask to finish."""
    entry = clone / "coordinator" / "bin" / "hook-run.py"
    procs = [
        subprocess.Popen(
            [sys.executable, str(entry), _OP],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env, cwd=str(clone), **no_console_creationflags(),
        )
        for _ in range(size)
    ]
    for proc in procs:
        out, _ = proc.communicate(_payload("echo hi"), timeout=60)
        assert proc.returncode == 0
        json.loads(out.decode("utf-8", "replace"))
    if not settle:
        return

    deadline = time.monotonic() + 30
    asking = True
    while asking and time.monotonic() < deadline:
        asking = [
            p for p in _processes_under(parent)
            if "hook-run.py" in " ".join(p.info.get("cmdline") or [])
        ]
        if asking:
            time.sleep(0.25)
    assert not asking, "detached asks still running after 30s"


def test_twelve_cold_hooks_started_together_launch_exactly_one_server(crowd_world):
    clone, env, log, parent, _base = crowd_world
    _run_crowd(clone, env, parent, _CROWD)
    starts = _starts(log)
    assert len(starts) == 1, f"{len(starts)} server starts from {_CROWD} cold hooks: {starts}"


def test_crowd_arriving_while_the_server_is_booting_launches_no_second_one(crowd_world):
    """A crowd launched the moment the first start is seen lands inside that boot's claim; the shim
    never publishes a breadcrumb, so only the claim can hold the crowd back. A fresh runtime base
    gives this case its own claim state."""
    clone, env, _log, parent, _base = crowd_world
    base = Path(os.path.realpath(tempfile.mkdtemp(prefix="c6rb-", dir="/tmp")))
    log = parent / "starts-booting.log"
    case_env = dict(env, COORDINATOR_WARM_RUNTIME_BASE=str(base), C6_START_LOG=str(log))
    try:
        _run_crowd(clone, case_env, parent, 1, settle=False)
        deadline = time.monotonic() + 20
        while not _starts(log) and time.monotonic() < deadline:
            time.sleep(0.02)
        booting = _starts(log)
        assert len(booting) == 1, f"expected one booting server before the crowd: {booting}"
        assert psutil_alive(int(booting[0].split(":")[0])), "the booting server exited before the crowd arrived"

        _run_crowd(clone, case_env, parent, _CROWD)

        # invariant: only a start inside the released grace is the gate failing; a later one is the claim lapsing.
        from coordinator_core.warm.breadcrumb import BOOT_CLAIM_RELEASED_GRACE_SECS

        early = [
            s for s in _starts(log)[1:]
            if _epoch(s) - _epoch(booting[0]) < BOOT_CLAIM_RELEASED_GRACE_SECS
        ]
        assert not early, f"a crowd during boot started more servers inside the claim: {_starts(log)}"
        assert psutil_alive(int(booting[0].split(":")[0])), "the booting server exited during the crowd"
    finally:
        shutil.rmtree(base, ignore_errors=True)


def psutil_alive(pid: int) -> bool:
    import psutil

    try:
        return psutil.Process(pid).is_running()
    except psutil.NoSuchProcess:
        return False
