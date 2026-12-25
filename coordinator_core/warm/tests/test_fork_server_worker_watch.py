"""A `forkserver` pool worker (the Linux default) lives with the server that asked for it and ends with it.

Its direct parent is the fork server, so a watch on the server's pid alone ended every such worker at start,
and a watch on the fork server alone leaves the worker behind when the fork server outlives the server.
Real processes: the start method decides who the parent is, which no stand-in shows.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.warm import server

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_FORK_SERVER_SCRIPT = """
import concurrent.futures, multiprocessing, os, subprocess, sys
from multiprocessing import forkserver
from coordinator_core.warm import server

def main():
    pool = concurrent.futures.ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("forkserver"), initializer=server._worker_process_init,
    )
    worker, parent = pool.submit(os.getpid).result(60), pool.submit(os.getppid).result(60)
    # A holder of the fork server's alive pipe keeps the fork server up after this process is gone, until the test
    # closes the holder's stdin.
    alive = forkserver._forkserver._forkserver_alive_fd
    subprocess.Popen(["cat"], stdin=int(sys.argv[1]), pass_fds=(alive,), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("PIDS", worker, parent, flush=True)
    sys.stdin.readline()
    print("STILL", pool.submit(os.getpid).result(10), flush=True)
    sys.stdin.readline()

if __name__ == "__main__":
    main()
"""


def _running(pid: int) -> bool:
    import psutil

    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="forkserver is the Linux default start method")
def test_a_fork_server_worker_lives_with_the_server_and_ends_with_it_while_the_fork_server_lives(tmp_path) -> None:
    script = tmp_path / "fork_server_pool.py"
    script.write_text(_FORK_SERVER_SCRIPT, encoding="utf-8")
    root = str(Path(server.__file__).resolve().parents[2])
    held, release = os.pipe()
    proc = subprocess.Popen(
        [sys.executable, str(script), str(held)], pass_fds=(held,), cwd=root, env={**os.environ, "PYTHONPATH": root},
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    os.close(held)
    try:
        line = next(l for l in proc.stdout if l.startswith("PIDS"))
        worker, fork_server = (int(v) for v in line.split()[1:])
        assert fork_server != proc.pid
        time.sleep(2.5)  # two polls of the watch
        proc.stdin.write("\n")
        proc.stdin.flush()
        assert next(l for l in proc.stdout if l.startswith("STILL")).split()[1] == str(worker)

        proc.kill()
        proc.wait(timeout=10)
        deadline = time.monotonic() + 10
        while _running(worker) and time.monotonic() < deadline:
            time.sleep(0.1)
        assert _running(fork_server), "the case needs a fork server that outlives its server"
        assert not _running(worker)
    finally:
        proc.kill()
        proc.wait(timeout=10)
        os.close(release)  # the holder ends, then the fork server, then any worker left
