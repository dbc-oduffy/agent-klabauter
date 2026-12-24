"""A test that ends the pytest process with ``os._exit(0)`` must not read as a passing run."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.testing import early_exit_guard
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

_ROOT = Path(__file__).resolve().parents[2]
_CONFTEST = """
from coordinator_core.testing import early_exit_guard
def pytest_configure(config): early_exit_guard.install(config)
def pytest_unconfigure(config): early_exit_guard.uninstall()
"""


def _run(tmp_path: Path, body: str) -> subprocess.CompletedProcess:
    (tmp_path / "conftest.py").write_text(_CONFTEST, encoding="utf-8")
    (tmp_path / "test_x.py").write_text(body, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(_ROOT)}
    env.pop("PYTEST_ADDOPTS", None)
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(tmp_path), "test_x.py"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, **no_console_creationflags(),
    )


def test_a_zero_exit_inside_a_test_fails_the_run_and_names_the_test(tmp_path: Path) -> None:
    out = _run(tmp_path, "import os\ndef test_dies(): os._exit(0)\n")
    assert out.returncode == early_exit_guard.EXIT_CODE
    assert "test_x.py::test_dies" in out.stderr


def test_an_exit_from_a_thread_an_earlier_test_left_names_that_thread(tmp_path: Path) -> None:
    body = (
        "import os, threading, time\n"
        "def leaked_server(): time.sleep(0.2); os._exit(0)\n"
        "def test_leaks(): threading.Thread(target=leaked_server, name='leaked', daemon=True).start()\n"
        "def test_innocent(): time.sleep(5)\n"
    )
    out = _run(tmp_path, body)
    assert out.returncode == 70
    assert "test_innocent" in out.stderr and "'leaked'" in out.stderr and "leaked_server" in out.stderr


def test_a_finished_run_and_a_non_zero_exit_keep_their_codes(tmp_path: Path) -> None:
    assert _run(tmp_path, "def test_ok(): pass\n").returncode == 0
    assert _run(tmp_path, "import os\ndef test_dies(): os._exit(3)\n").returncode == 3


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork only")
def test_a_forked_child_still_exits_zero(tmp_path: Path) -> None:
    body = "import os\ndef test_fork():\n    pid = os.fork()\n    if pid == 0: os._exit(0)\n    assert os.waitpid(pid, 0)[1] == 0\n"
    assert _run(tmp_path, body).returncode == 0


def test_this_session_is_guarded() -> None:
    assert os.environ.get("PYTEST_XDIST_WORKER") or early_exit_guard.installed()
