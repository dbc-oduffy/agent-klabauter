"""A program run by `script_host` ends as the same program does when it is started: the real start is the oracle."""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from coordinator_core.testing import process_starts, script_host

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ROOT = Path(script_host.__file__).resolve().parents[2]


def _hosted(argv, cwd, env, given: bytes) -> tuple[int, bytes, bytes]:
    program = script_host.parse(argv)
    assert program is not None
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        stdin.write(given)
        stdin.seek(0)
        code = script_host.run(
            program, cwd=str(cwd), env=env, stdin=stdin.fileno(), stdout=out.fileno(), stderr=err.fileno()
        )
        out.seek(0)
        err.seek(0)
        return code, out.read(), err.read()


def _started(argv, cwd, env, given: bytes) -> tuple[int, bytes, bytes]:
    with process_starts._Unseen():
        done = subprocess.run([sys.executable, *argv], cwd=cwd, env=env, input=given, capture_output=True)
    return done.returncode, done.stdout, done.stderr


_PROGRAMS = {
    "arguments": ["-c", "import sys; print(sys.argv, sys.path[0]); sys.exit(3)", "a", "b"],
    "traceback": ["-c", "def f():\n    raise ValueError('x')\nf()"],
    "exit_text": ["-c", "import sys; sys.exit('boom')"],
    "hard_exit": ["-c", "import atexit, os; atexit.register(print, 'no'); os.write(1, b'raw'); os._exit(9)"],
    "input": ["-c", "import sys; d = sys.stdin.read(); print(len(d), d.upper())"],
    "exit_functions": ["-c", "import atexit; atexit.register(print, 'bye'); print('x')"],
    "child": ["-c", "import subprocess, sys; subprocess.run([sys.executable, '-c', 'print(5)']); print(6)"],
    "thread": ["-c", "import threading, time; threading.Thread(target=lambda: (time.sleep(.05), print('t'))).start(); print('m')"],
    "pool": ["-c", "from concurrent.futures import ThreadPoolExecutor as T; p = T(2); print(p.submit(lambda: 4).result())"],
    "daemon": ["-c", "import queue, threading; q = queue.SimpleQueue(); threading.Thread(target=q.get, daemon=True).start(); print(1)"],
    "folder": ["-c", "import os; os.environ['Q'] = '1'; os.chdir('/'); print(os.getcwd(), os.environ.get('HOME'))"],
    "warnings": ["-c", "import warnings, logging; warnings.warn('d', DeprecationWarning); logging.getLogger('a').warning('w')"],
    "syntax": ["-c", "1/"],
    "unencodable": ["-c", "print('\\udcff')"],
    "names": ["-c", "print(__name__, sorted(dir()))"],
    "streams": ["-c", "import sys; print([(s.encoding, s.errors, s.line_buffering) for s in (sys.stdin, sys.stdout, sys.stderr)])"],
    "path": ["-c", "import sys; print(sys.path)"],
    "no_test_runner": ["-c", "import sys; print('pytest' in sys.modules, 'coordinator_core' in sys.modules)"],
    "audit": ["-c", "import sys; sys.addaudithook(lambda e, a: e == 'x' and print('seen', a)); sys.audit('x', 1)"],
    "patched": ["-c", "import os, shutil; shutil.copytree = lambda *a: os._exit(1); os.replace = shutil.copytree; os._exit(3)"],
    "exec": ["-c", "import os, sys; os.execv(sys.executable, [sys.executable, '-c', 'import sys; print(sys.stdin.read()); sys.exit(4)'])"],
    "exec_shell": ["-c", "import os; os.execvp('sh', ['sh', '-c', 'cat; exit 5'])"],
    "parent": ["-c", "import os; os.kill(os.getpid(), 0); print(os.getppid() > 1)"],
    "library_module": ["-m", "json.tool"],
    "missing_module": ["-m", "nosuchmodule"],
    "own_script": [str(_ROOT / "coordinator/bin/model-for-role.py"), "codex", "executor"],
}


@pytest.mark.parametrize(
    "environment", [{}, {"PYTHONUTF8": "1"}, {"PYTHONIOENCODING": "latin-1"}, {"PYTHONUNBUFFERED": "1"}],
    ids=["plain", "utf8", "latin1", "unbuffered"],
)
@pytest.mark.parametrize("name", list(_PROGRAMS))
def test_a_hosted_program_ends_as_a_started_one(name, environment, tmp_path) -> None:
    if environment and name not in ("streams", "unencodable", "input", "child", "traceback"):
        pytest.skip("this environment changes only how text is read and written")
    env = {**os.environ, **environment}
    argv, given = _PROGRAMS[name], b'{"a": 1}'
    before = (os.getcwd(), dict(os.environ), list(sys.path), set(threading.enumerate()), sys.stdout, sys.modules["pytest"])
    assert _hosted(argv, _ROOT, env, given) == _started(argv, _ROOT, env, given)
    after = (os.getcwd(), dict(os.environ), list(sys.path), set(threading.enumerate()), sys.stdout, sys.modules["pytest"])
    assert after == before


def test_what_a_program_replaced_is_put_back() -> None:
    before = shutil.copytree, json.loads
    _hosted(["-c", "import json, shutil; shutil.copytree = json.loads = None"], _ROOT, dict(os.environ), b"")
    assert (shutil.copytree, json.loads) == before


@pytest.mark.parametrize("code", [
    "import os; os.setsid()", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)", "import os; os.kill(os.getppid(), 15)",
    "import os; os.killpg(0, 15)", "import signal; signal.alarm(5)", "import sys; sys.settrace(None)"])
@pytest.mark.skipif(os.name == "nt", reason="POSIX calls")
def test_what_cannot_be_undone_needs_a_process(code) -> None:
    with pytest.raises(script_host.NotInProcess):
        _hosted(["-c", code], _ROOT, dict(os.environ), b"")


@pytest.mark.parametrize("argv", [["-O", "x.py"], ["-X", "dev", "x.py"], ["-"], [], ["-c"], ["-i", "x.py"]])
def test_an_interpreter_of_its_own_is_left_alone(argv) -> None:
    assert script_host.parse(argv) is None


def test_a_daemon_thread_that_outlives_an_exception_is_ended_where_it_waits_next() -> None:
    first: queue.SimpleQueue = queue.SimpleQueue()
    then: queue.SimpleQueue = queue.SimpleQueue()

    def work() -> None:
        try:
            first.get()
        except SystemExit:
            pass
        then.get()

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    script_host._end_daemon(thread)
    assert not thread.is_alive()
