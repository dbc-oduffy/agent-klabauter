"""test_with_suite_mutex.py -- coverage for `coordinator/bin/with-suite-mutex`,
the repo-agnostic acquiring wrapper for the machine-wide test-suite mutex
(`coordinator_core.testing.suite_mutex`, DR-088 layer 6 take side).

Purpose: the mutex's READ side (the `bash_guards` deny check) has always
worked, but its TAKE side was wired into exactly two in-repo callers
(`full_runner.py`, `validate-fast-and-packageability.py`). This wrapper
closes the gap for every other caller (bare pytest, pnpm, a consumer-repo's
own runner). This suite pins:

1. Two concurrent invocations serialize: the second waits for the first
   rather than running alongside it (observed via a start/end timestamp
   file each child appends to -- no overlap in the interval each occupies).
2. The lock's recorded PID is the CHILD's, not the wrapper's own PID --
   the module docstring's PID-LIVENESS contract this wrapper exists to
   satisfy.
3. The wrapper's exit code is the child's, verbatim, on both a zero and a
   non-zero child exit.
4. The lock directory is gone after the wrapper exits, on both the success
   and the failure path.
5. An interrupted (SIGINT/SIGTERM-equivalent) run does not leave the lock
   behind.
6. The `--` separator is required and rejected when absent or empty.
7. A `--max-runtime` ceiling kills a child that stops making progress,
   kills its DESCENDANTS too, releases the mutex, and exits 124 -- the
   wedge that made this necessary is an xdist controller deadlock, where
   pytest's own `--timeout`/`--session-timeout` provably cannot fire
   because no test is running to fire them.
8. Invoked as an ENTRYPOINT via the sanctioned `python3 <path>` invocation
   (mode 100644, no shebang, per the ratified `coordinator/bin/`
   convention, `e167d08d1`) across a real subprocess boundary, the child's
   stdout and stderr both reach the parent's streams.

Each test isolates the mutex under a per-test `COORDINATOR_SETTINGS_HOME`
(tmp_path) so concurrent test runs on this shared machine never contend for
the SAME lock directory the suite is exercising.

Run:
    pytest coordinator/bin/tests/test_with_suite_mutex.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
from coordinator_core.testing import git_setup


# Declared, not excused: this file spawns real processes because the behaviour under
# test IS the spawn. _BASELINE is shrink-only pre-existing residue and is explicitly
# not the route for a new file -- test_no_new_spawning_tests.py Rule 2.
pytestmark = [
    pytest.mark.cadence,
    pytest.mark.spawns_process,
]


_REPO_ROOT = Path(__file__).resolve().parents[3]
_WRAPPER = _REPO_ROOT / "coordinator" / "bin" / "with-suite-mutex"


def _load_wrapper_module():
    """Import the entrypoint (no `.py` suffix, so not import-discoverable)
    in-process, so a fault can be injected between `suspend()` and
    `resume()` -- the exact window a subprocess-boundary test cannot reach
    into.
    """
    import importlib.machinery

    loader = importlib.machinery.SourceFileLoader(
        "with_suite_mutex_under_test", str(_WRAPPER)
    )
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _run(args, *, env, timeout=60):
    # Outside any git repo: a run here must not leave a last-run pair in the real checkout.
    cwd = Path(env["COORDINATOR_SETTINGS_HOME"])
    cwd.mkdir(parents=True, exist_ok=True)
    return subprocess.run(
        [sys.executable, str(_WRAPPER)] + args,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _base_env(settings_home: Path) -> dict:
    env = dict(os.environ)
    env["COORDINATOR_SETTINGS_HOME"] = str(settings_home)
    env.pop("CLAUDE_SESSION_ID", None)
    env.pop("CLAUDE_CODE_SESSION_ID", None)
    env.pop("COORDINATOR_SESSION_ID", None)
    return env


class _PsutilWithProcess:
    """psutil with only `Process` replaced, as seen by the wrapper module.

    Patching `psutil.Process` itself would also blind conftest's foreign-kill
    guard, which resolves a pid's parents through the real class."""

    def __init__(self, real, fake_process):
        self._real = real
        self.Process = lambda _pid: fake_process

    def __getattr__(self, name):
        return getattr(self._real, name)


def _legacy_lock_dir(settings_home: Path) -> Path:
    return settings_home / "test-suite-mutex.lock"


def _lock_dir(settings_home: Path, cwd: "Path | None" = None) -> Path:
    """The resource lock a wrapper run started in ``cwd`` (default: the settings home, as ``_run`` does) holds."""
    from coordinator_core.testing import suite_admission, suite_mutex

    with mock.patch.dict(os.environ, {"COORDINATOR_SETTINGS_HOME": str(settings_home)}):
        key = suite_admission.resource_key(Path(cwd if cwd is not None else settings_home))
        return suite_mutex.lock_path(key[0])


def test_missing_separator_is_rejected(tmp_path):
    env = _base_env(tmp_path)
    result = _run(["python3", "-c", "print(1)"], env=env)
    assert result.returncode == 2
    assert "--" in result.stderr


def test_empty_command_after_separator_is_rejected(tmp_path):
    env = _base_env(tmp_path)
    result = _run(["--"], env=env)
    assert result.returncode == 2
    assert "--" in result.stderr


def test_leading_assignments_become_the_childs_environment(tmp_path):
    env = _base_env(tmp_path)
    env.pop("SUITE_TAG", None)
    check = "import os, sys; sys.exit(0 if os.environ.get('SUITE_TAG') == 'a b=c' else 9)"
    assert _run(["--", "SUITE_TAG=a b=c", sys.executable, "-c", check], env=env).returncode == 0
    assert _run(["--", sys.executable, "-c", check], env=env).returncode == 9
    alone = _run(["--", "SUITE_TAG=1"], env=env)
    assert alone.returncode == 2 and "no command after" in alone.stderr


def test_the_program_is_looked_up_on_the_assigned_path(tmp_path):
    env = _base_env(tmp_path)
    empty = tmp_path / "empty"
    empty.mkdir()
    name = os.path.basename(sys.executable)
    env["PATH"] = os.pathsep.join([os.path.dirname(sys.executable), env.get("PATH", "")])
    assert _run(["--", name, "-c", "pass"], env=env).returncode == 0
    missing = _run(["--", f"PATH={empty}", name, "-c", "pass"], env=env)
    assert missing.returncode == 127 and "assigned PATH" in missing.stderr


def test_assignments_are_part_of_the_reuse_key_and_not_of_the_scope(tmp_path):
    from coordinator_core.testing.suite_run_reuse import command_key

    keys = [command_key([*words, sys.executable, "-m", "pytest"]) for words in ([], ["A=1"], ["A=2"])]
    assert len({tuple(key) for key in keys}) == 3
    assert keys[1] == ["A=1", *keys[0]]
    wrapper = _load_wrapper_module()
    (tmp_path / "test_x.py").write_text("", encoding="utf-8")
    assert wrapper._is_scoped(["python3", "-B", "-m", "pytest", "test_x.py"], str(tmp_path))


def test_exit_code_propagates_success(tmp_path):
    env = _base_env(tmp_path)
    result = _run(["--", sys.executable, "-c", "import sys; sys.exit(0)"], env=env)
    assert result.returncode == 0
    assert not _lock_dir(tmp_path).exists()


def test_exit_code_propagates_failure(tmp_path):
    env = _base_env(tmp_path)
    result = _run(["--", sys.executable, "-c", "import sys; sys.exit(7)"], env=env)
    assert result.returncode == 7
    assert not _lock_dir(tmp_path).exists()


def test_recorded_pid_is_childs_not_wrappers(tmp_path):
    """The lock's meta.json pid must be the child's PID, never the wrapper's."""
    env = _base_env(tmp_path)
    marker = tmp_path / "meta_snapshot.json"
    script = (
        "import json, os, pathlib, sys, time\n"
        "lock = pathlib.Path(sys.argv[1])\n"
        "deadline = time.time() + 20\n"
        "meta = None\n"
        "while time.time() < deadline:\n"
        "    p = lock / 'meta.json'\n"
        "    if p.is_file():\n"
        "        try:\n"
        "            meta = json.loads(p.read_text())\n"
        "            break\n"
        "        except Exception:\n"
        "            pass\n"
        "    time.sleep(0.05)\n"
        "pathlib.Path(sys.argv[2]).write_text(json.dumps({'meta': meta, 'pid': os.getpid()}))\n"
    )
    lock_dir = _lock_dir(tmp_path)
    result = _run(
        ["--", sys.executable, "-c", script, str(lock_dir), str(marker)],
        env=env,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(marker.read_text())
    assert payload["meta"] is not None, "child never observed lock metadata"
    assert payload["meta"]["pid"] == payload["pid"], (
        f"recorded pid {payload['meta']['pid']} != child pid {payload['pid']}"
    )


def test_second_invocation_waits_for_first(tmp_path):
    """Two concurrent invocations must not overlap execution."""
    env = _base_env(tmp_path)
    log_path = tmp_path / "timeline.log"
    script = (
        "import sys, time\n"
        "label = sys.argv[1]\n"
        "log_path = sys.argv[2]\n"
        "with open(log_path, 'a') as f:\n"
        "    f.write(f'{label} start {time.time()}\\n')\n"
        "time.sleep(1.0)\n"
        "with open(log_path, 'a') as f:\n"
        "    f.write(f'{label} end {time.time()}\\n')\n"
    )

    results = {}

    def _launch(label):
        results[label] = _run(
            ["--", sys.executable, "-c", script, label, str(log_path)],
            env=env,
            timeout=30,
        )

    t1 = threading.Thread(target=_launch, args=("A",))
    t2 = threading.Thread(target=_launch, args=("B",))
    t1.start()
    time.sleep(0.2)
    t2.start()
    t1.join(timeout=30)
    t2.join(timeout=30)

    for label in ("A", "B"):
        assert results[label].returncode == 0, results[label].stderr

    lines = log_path.read_text().strip().splitlines()
    events = {}
    for line in lines:
        label, kind, ts = line.split()
        events.setdefault(label, {})[kind] = float(ts)

    a_start, a_end = events["A"]["start"], events["A"]["end"]
    b_start, b_end = events["B"]["start"], events["B"]["end"]

    overlap = a_start < b_end and b_start < a_end
    assert not overlap, f"intervals overlapped: A=({a_start},{a_end}) B=({b_start},{b_end})"
    assert not _lock_dir(tmp_path).exists()


def test_same_session_concurrent_invocations_do_not_overlap(tmp_path):
    """Two invocations sharing one session id (an admit loop's duplicate gate) serialize."""
    env = _base_env(tmp_path)
    env["CLAUDE_CODE_SESSION_ID"] = "shared-session"
    log_path = tmp_path / "timeline.log"
    script = (
        "import sys, time\n"
        "label, log_path = sys.argv[1], sys.argv[2]\n"
        "with open(log_path, 'a') as f:\n"
        "    f.write(f'{label} start {time.time()}\\n')\n"
        "time.sleep(1.5)\n"
        "with open(log_path, 'a') as f:\n"
        "    f.write(f'{label} end {time.time()}\\n')\n"
    )
    results = {}

    def _launch(label):
        results[label] = _run(
            ["--", sys.executable, "-c", script, label, str(log_path)], env=env, timeout=60
        )

    t1 = threading.Thread(target=_launch, args=("A",))
    t2 = threading.Thread(target=_launch, args=("B",))
    t1.start()
    time.sleep(0.5)
    t2.start()
    t1.join(timeout=60)
    t2.join(timeout=60)

    for label in ("A", "B"):
        assert results[label].returncode == 0, results[label].stderr
    events = {}
    for line in log_path.read_text().strip().splitlines():
        label, kind, ts = line.split()
        events.setdefault(label, {})[kind] = float(ts)
    a, b = events["A"], events["B"]
    assert not (a["start"] < b["end"] and b["start"] < a["end"]), f"overlapped: {a} {b}"
    assert not _lock_dir(tmp_path).exists()


def test_wrapped_child_with_same_session_id_reacquires_nested(tmp_path):
    """The runner the wrapper spawns (same session owner) still re-enters the held mutex."""
    env = _base_env(tmp_path)
    env["CLAUDE_CODE_SESSION_ID"] = "shared-session"
    env["PYTHONPATH"] = str(_REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    script = (
        "import sys\n"
        "from coordinator_core.testing import suite_mutex\n"
        "sys.exit(0 if suite_mutex.acquire(suite_mutex.mutex_owner('x'), 'nested') else 3)\n"
    )
    result = _run(["--", sys.executable, "-c", script], env=env)
    assert result.returncode == 0, result.stderr


def test_interrupted_run_releases_lock(tmp_path):
    """A SIGINT/terminate to the wrapper during a child run leaves no lock."""
    env = _base_env(tmp_path)
    started_marker = tmp_path / "started"
    script = (
        "import pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text('1')\n"
        "time.sleep(30)\n"
    )
    # popup-intentional-last-resort: CTRL_BREAK_EVENT delivery requires a
    # real console process group -- CREATE_NO_WINDOW suppresses the console
    # entirely, which silently drops the signal this test depends on.
    creationflags = 0
    if sys.platform == "win32":
        # CREATE_NEW_PROCESS_GROUP isolates the wrapper (and its child) into
        # its own console process group, so CTRL_BREAK_EVENT below reaches
        # only this process tree -- not the pytest runner sending it.
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [sys.executable, str(_WRAPPER), "--", sys.executable, "-c", script, str(started_marker)],
        cwd=str(tmp_path),
        env=env,
        creationflags=creationflags,
    )
    deadline = time.time() + 15
    while time.time() < deadline and not started_marker.exists():
        time.sleep(0.05)
    assert started_marker.exists(), "child never started"

    time.sleep(0.3)
    import signal as _signal

    if sys.platform == "win32":
        # The wrapper may own a console this process is not attached to (a
        # console-less pytest spawns it windowless), so the event is sent from a
        # helper that attaches to the wrapper's console first.
        helper = (
            "import ctypes, sys\n"
            "k = ctypes.windll.kernel32\n"
            "k.FreeConsole()\n"
            "assert k.AttachConsole(int(sys.argv[1]))\n"
            "k.SetConsoleCtrlHandler(None, True)\n"
            "assert k.GenerateConsoleCtrlEvent(1, int(sys.argv[1]))\n"
        )
        subprocess.run(
            [sys.executable, "-c", helper, str(proc.pid)],
            check=True, timeout=15, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    else:
        proc.send_signal(_signal.SIGINT)
    proc.wait(timeout=20)

    deadline = time.time() + 10
    while time.time() < deadline and _lock_dir(tmp_path).exists():
        time.sleep(0.1)
    assert not _lock_dir(tmp_path).exists(), "lock directory leaked after interrupt"


def test_entrypoint_executed_directly_streams_output(tmp_path):
    """Run the entrypoint the way a real caller does -- `python3 <path>`
    on POSIX, or the co-located `.cmd` launcher on Windows -- per the
    ratified `coordinator/bin/` convention (`e167d08d1`): NO shebang, NO
    exec bit (mode 100644). This is distinct from every other test in this
    file (which imports the module in-process) in that it goes through a
    real subprocess boundary, the same one a live caller crosses.

    Also pins the output-passthrough contract itself: the child's stdout
    and stderr text must both survive to the wrapper's own stdout/stderr,
    unmodified and uncombined.
    """
    env = _base_env(tmp_path)
    stdout_marker = "CHILD_STDOUT_MARKER_%d" % os.getpid()
    stderr_marker = "CHILD_STDERR_MARKER_%d" % os.getpid()
    # Single-line -c body (`;`-joined, no embedded newline): a `.cmd`
    # shim forwards argv via `%*`, which does not reliably preserve an
    # embedded newline inside one argv element across the batch-file hop --
    # a cmd.exe/batch quirk unrelated to this wrapper's own behavior.
    script = f"import sys; print({stdout_marker!r}); sys.stderr.write({stderr_marker!r} + chr(10))"
    # Windows cannot CreateProcess a shebangless extensionless file directly
    # -- native Windows resolves a bare entrypoint via its co-located
    # `.cmd` shim (generated by gen-launcher-shim.py), the same way a
    # caller typing the bare name in cmd.exe/PowerShell would. POSIX
    # invokes it as `python3 <path>` per the ratified convention.
    if sys.platform == "win32":
        # subprocess.run cannot CreateProcess a .cmd file directly without
        # shell=True (batch files are not standalone Win32 executables) --
        # invoke it via an explicit `cmd /c` argv instead, which resolves
        # and runs the shim exactly as a caller typing the bare name would,
        # with no shell-injection surface (every operand stays a distinct
        # argv element, never string-concatenated).
        argv = ["cmd", "/c", str(_WRAPPER) + ".cmd", "--", sys.executable, "-c", script]
    else:
        argv = [sys.executable, str(_WRAPPER), "--", sys.executable, "-c", script]
    result = subprocess.run(
        argv,
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert stdout_marker in result.stdout, (
        f"child stdout not observed on wrapper stdout: {result.stdout!r}"
    )
    assert stderr_marker in result.stderr, (
        f"child stderr not observed on wrapper stderr: {result.stderr!r}"
    )
    assert stderr_marker not in result.stdout, "stderr leaked onto stdout"
    assert stdout_marker not in result.stderr, "stdout leaked onto stderr"


def test_non_interrupt_exception_before_resume_reaps_child(tmp_path):
    """A lock I/O failure must reap the child suspended pending admission."""
    module = _load_wrapper_module()
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if sys.platform == "win32":
        flags |= 0x4  # CREATE_SUSPENDED
    real_process = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        creationflags=flags,
    )
    try:
        resumed = []

        class _FakeHeld:
            def __enter__(self_inner):
                raise RuntimeError("simulated lock I/O failure")

            def __exit__(self_inner, *exc_info):
                return False

        fake_ps_process = mock.Mock()
        fake_ps_process.suspend = mock.Mock()

        def _fake_resume():
            resumed.append(True)
            real_process.terminate()

        fake_ps_process.resume = _fake_resume

        with mock.patch.object(module.subprocess, "Popen", return_value=real_process), \
             mock.patch.object(module, "psutil", _PsutilWithProcess(module.psutil, fake_ps_process)), \
             mock.patch.object(module.suite_admission, "held", return_value=_FakeHeld()):
            with pytest.raises(RuntimeError, match="simulated lock I/O failure"):
                module.main(["--", sys.executable, "-c", "print(1)"])

        assert bool(resumed) == (sys.platform != "win32")
        real_process.wait(timeout=10)
        assert real_process.poll() is not None, "child was never reaped"
    finally:
        if real_process.poll() is None:
            real_process.kill()
            real_process.wait()


def _write_grant_file(settings_home: Path, sid: str, run: str, issuer: str = "holder-sid") -> None:
    path = settings_home / "state" / "group-em" / "slot-grants" / issuer / f"{sid}.{run}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}", encoding="utf-8")


def _grant_env(monkeypatch, tmp_path, sid="sess-1"):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    for var in ("CLAUDE_SESSION_ID", "COORDINATOR_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)


def test_slot_grant_declared_maps_a_live_grant_to_ram_and_vram(tmp_path, monkeypatch):
    from coordinator_core.group_em import slot_grant

    module = _load_wrapper_module()
    _grant_env(monkeypatch, tmp_path)
    _write_grant_file(tmp_path, "sess-1", "run-a")
    record = {"declared_peak_mb": 22528, "declared_vram_mb": 3072}
    seen = []

    def _check(sid, run, *a, **kw):
        seen.append((sid, run))
        return True, record

    monkeypatch.setattr(slot_grant, "check_slot_grant", _check)
    assert module._slot_grant_declared() == {"ram_mb": 22528.0, "vram_mib": 3072.0}
    assert seen == [("sess-1", "run-a")]


def test_slot_grant_declared_omits_vram_when_the_grant_declares_none(tmp_path, monkeypatch):
    from coordinator_core.group_em import slot_grant

    module = _load_wrapper_module()
    _grant_env(monkeypatch, tmp_path)
    _write_grant_file(tmp_path, "sess-1", "run-a")
    monkeypatch.setattr(slot_grant, "check_slot_grant", lambda *a, **k: (True, {"declared_peak_mb": 4096}))
    assert module._slot_grant_declared() == {"ram_mb": 4096.0}


def test_slot_grant_declared_is_none_without_a_live_grant(tmp_path, monkeypatch):
    from coordinator_core.group_em import slot_grant

    module = _load_wrapper_module()
    _grant_env(monkeypatch, tmp_path)
    assert module._slot_grant_declared() is None  # no grant files at all
    _write_grant_file(tmp_path, "sess-1", "run-a")
    _write_grant_file(tmp_path, "other-sess", "run-b")
    monkeypatch.setattr(slot_grant, "check_slot_grant", lambda *a, **k: (False, {"declared_peak_mb": 4096}))
    assert module._slot_grant_declared() is None  # a refused grant is no grant
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID")
    assert module._slot_grant_declared() is None  # no session id


def test_slot_grant_declared_never_raises(tmp_path, monkeypatch):
    from coordinator_core.group_em import slot_grant

    module = _load_wrapper_module()
    _grant_env(monkeypatch, tmp_path)
    _write_grant_file(tmp_path, "sess-1", "run-a")

    def _boom(*a, **k):
        raise RuntimeError("store unreadable")

    monkeypatch.setattr(slot_grant, "check_slot_grant", _boom)
    assert module._slot_grant_declared() is None


@pytest.mark.parametrize("declared", [{"ram_mb": 22528.0, "vram_mib": 3072.0}, None])
def test_main_passes_the_slot_grant_declared_peak_to_held(monkeypatch, declared):
    module = _load_wrapper_module()
    captured = {}

    class _FakeHeld:
        def __enter__(self_inner):
            return module.suite_admission.Admission(admitted=False)

        def __exit__(self_inner, *exc_info):
            return False

    def _held(*args, **kwargs):
        captured.update(kwargs)
        return _FakeHeld()

    monkeypatch.setattr(module, "_slot_grant_declared", lambda: declared)
    monkeypatch.setattr(module.suite_admission, "held", _held)
    assert module.main(["--", sys.executable, "-c", "print(1)"]) == module._MUTEX_HELD_EXIT_CODE
    assert captured["declared"] == declared


def test_owner_label_forwarded(tmp_path):
    env = _base_env(tmp_path)
    marker = tmp_path / "owner_snapshot.json"
    script = (
        "import json, pathlib, sys, time\n"
        "lock = pathlib.Path(sys.argv[1])\n"
        "deadline = time.time() + 20\n"
        "meta = None\n"
        "while time.time() < deadline:\n"
        "    p = lock / 'meta.json'\n"
        "    if p.is_file():\n"
        "        try:\n"
        "            meta = json.loads(p.read_text())\n"
        "            break\n"
        "        except Exception:\n"
        "            pass\n"
        "    time.sleep(0.05)\n"
        "pathlib.Path(sys.argv[2]).write_text(json.dumps(meta))\n"
    )
    lock_dir = _lock_dir(tmp_path)
    result = _run(
        [
            "--owner-label",
            "my-custom-label",
            "--",
            sys.executable,
            "-c",
            script,
            str(lock_dir),
            str(marker),
        ],
        env=env,
    )
    assert result.returncode == 0, result.stderr
    meta = json.loads(marker.read_text())
    assert meta is not None
    assert meta["owner"] == "my-custom-label-pid-%d" % meta["pid"] or meta["owner"].startswith(
        "my-custom-label"
    )


@pytest.mark.skipif(
    sys.platform != "win32",
    reason="PATHEXT resolution is a Windows-only concern: POSIX execvp already "
    "searches PATH for a bare name, so this regression cannot reproduce there.",
)
def test_bare_name_resolves_a_cmd_shim_on_windows(tmp_path):
    """A bare `pnpm`-style name naming a `.cmd` shim must run, not WinError 2.

    Reported independently by three sibling repos (2026-08-11, 2026-08-16 x2)
    against `main`'s `subprocess.Popen(command)`: CreateProcess performs no
    PATHEXT resolution, so every `.cmd` shim on PATH -- pnpm, npm, yarn, npx --
    failed here while resolving fine from a shell.
    """
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    (shim_dir / "fakepnpm.cmd").write_text("@echo off\r\nexit /b 7\r\n", encoding="ascii")

    env = _base_env(tmp_path)
    env["PATH"] = f"{shim_dir}{os.pathsep}{env['PATH']}"

    result = _run(["--", "fakepnpm"], env=env)

    assert "WinError 2" not in result.stderr, result.stderr
    assert result.returncode == 7, (result.returncode, result.stdout, result.stderr)


@pytest.mark.deliberate_wall_clock(
    reason="bounds the max-runtime ceiling on a child that sleeps forever -- a kill deadline "
    "against wall-clock hang time, invisible to process/CPU time"
)
def test_max_runtime_kills_a_stuck_child_and_releases_the_lock(tmp_path):
    """A child that never exits is killed at the ceiling, not waited on forever.

    Regression for the 2026-08-25 fast-tier hang: an xdist worker died
    uninterruptibly, the controller blocked in `dsession.loop_once` ->
    `queue.get()`, every surviving worker sat idle in `execnet ... serve()`,
    and because NO test was running neither `--timeout` nor
    `--session-timeout` could fire. The run hung indefinitely while holding
    the machine-wide mutex, which blocks every other session's suite -- so
    the lock being gone afterwards is the load-bearing assertion here, not
    the exit code.
    """
    env = _base_env(tmp_path)
    started = time.monotonic()
    result = _run(
        ["--max-runtime", "5", "--", sys.executable, "-c", "import time; exec('while True: time.sleep(5)')"],
        env=env,
        timeout=90,
    )
    elapsed = time.monotonic() - started

    assert result.returncode == 124, result.stderr
    assert not _lock_dir(tmp_path).exists(), "ceiling must release the mutex"
    # Generous upper bound: the ceiling plus terminate/kill escalation, sized so
    # a loaded box cannot flake it. The point is bounded-vs-unbounded, not a
    # tight deadline -- the failure this guards against never returned AT ALL.
    assert elapsed < 60, f"ceiling did not bound the run (took {elapsed:.1f}s)"


def test_max_runtime_kills_grandchildren_not_just_the_direct_child(tmp_path):
    """The tree, not the child. pytest-xdist's workers are children of the
    controller, and killing only the controller leaves them alive in
    `execnet ... serve()` holding real memory -- observed 2026-08-25, where
    six orphaned workers had to be killed by hand afterwards.
    """
    psutil = pytest.importorskip("psutil")
    env = _base_env(tmp_path)
    marker = tmp_path / "grandchild_pid.txt"
    result = _run(
        ["--max-runtime", "5", "--", sys.executable, "-c", 'import subprocess, sys, pathlib, time; gc = subprocess.Popen([sys.executable, \'-c\', "import time; exec(\'while True: time.sleep(5)\')"]); pathlib.Path(sys.argv[1]).write_text(str(gc.pid)); exec(\'while True: time.sleep(5)\')', str(marker)],
        env=env,
        timeout=90,
    )

    assert result.returncode == 124, result.stderr
    assert marker.is_file(), "grandchild never started -- test did not exercise the tree"
    grandchild_pid = int(marker.read_text().strip())

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if not psutil.pid_exists(grandchild_pid):
            break
        time.sleep(0.25)
    else:
        # Never leak a spinning orphan out of a failing test.
        try:
            psutil.Process(grandchild_pid).kill()
        except psutil.Error:
            pass
        pytest.fail(f"grandchild {grandchild_pid} survived the ceiling -- tree kill regressed")


def test_max_runtime_zero_is_unbounded_and_a_normal_child_is_untouched(tmp_path):
    """`0` disables the ceiling, and a command that finishes normally is never
    interfered with -- the ceiling is a backstop, not a budget.
    """
    env = _base_env(tmp_path)
    result = _run(
        ["--max-runtime", "0", "--", sys.executable, "-c", "import sys; sys.exit(3)"],
        env=env,
    )
    assert result.returncode == 3
    assert not _lock_dir(tmp_path).exists()


def test_acquire_states_the_active_ceiling_on_stderr(tmp_path):
    env = _base_env(tmp_path)
    explicit = _run(["--max-runtime", "123", "--", sys.executable, "-c", "pass"], env=env)
    assert explicit.returncode == 0
    assert "max-runtime ceiling 123s" in explicit.stderr
    default = _run(["--", sys.executable, "-c", "pass"], env=env)
    assert "max-runtime ceiling 2700s" in default.stderr
    unbounded = _run(["--max-runtime", "0", "--", sys.executable, "-c", "pass"], env=env)
    assert "ceiling disabled" in unbounded.stderr


def test_max_runtime_rejects_a_non_numeric_value(tmp_path):
    env = _base_env(tmp_path)
    result = _run(
        ["--max-runtime", "soon", "--", sys.executable, "-c", "print(1)"], env=env
    )
    assert result.returncode == 2
    assert "--max-runtime" in result.stderr


def test_wait_returns_immediately_when_mutex_is_free(tmp_path):
    env = _base_env(tmp_path)
    result = _run(["--wait"], env=env, timeout=30)
    assert result.returncode == 0, result.stderr
    assert not _lock_dir(tmp_path).exists()


def test_wait_blocks_until_holder_releases_then_exits_zero(tmp_path):
    """The wait the guard's refusal names: unblocks when the holder's run ends."""
    env = _base_env(tmp_path)
    holder = threading.Thread(
        target=lambda: _run(
            ["--", sys.executable, "-c", "import time; time.sleep(2.0)"],
            env=env, timeout=30,
        )
    )
    holder.start()
    deadline = time.monotonic() + 15
    while not _lock_dir(tmp_path).exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _lock_dir(tmp_path).exists(), "holder never took the mutex"

    started = time.monotonic()
    result = _run(["--wait"], env=env, timeout=30)
    waited = time.monotonic() - started
    holder.join(timeout=30)

    assert result.returncode == 0, result.stderr
    assert waited > 0.5, f"--wait returned while the mutex was still held ({waited:.2f}s)"
    assert not _lock_dir(tmp_path).exists()


def test_wait_times_out_naming_the_holder(tmp_path):
    env = _base_env(tmp_path)
    holder = threading.Thread(
        target=lambda: _run(
            ["--",
             sys.executable, "-c", "import time; time.sleep(4.0)"],
            env=env, timeout=30,
        )
    )
    holder.start()
    deadline = time.monotonic() + 15
    while not _lock_dir(tmp_path).exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    result = _run(["--wait", "--wait-timeout", "0.5"], env=env, timeout=30)
    holder.join(timeout=30)

    assert result.returncode == 1
    assert "time.sleep(4.0)" in result.stderr


def _admission_queue(settings_home: Path) -> Path:
    """The worktree admission queue path a wrapper started in the settings home queues on."""
    from coordinator_core.testing import suite_admission

    with mock.patch.dict(os.environ, {"COORDINATOR_SETTINGS_HOME": str(settings_home)}):
        return suite_admission.admission_queue_path(suite_admission.resource_key(Path(settings_home))[0])


def _queue_names(settings_home: Path) -> list:
    from coordinator_core.testing import suite_mutex

    qdir = suite_mutex._queue_dir(_admission_queue(settings_home))
    return sorted(os.listdir(qdir)) if qdir.is_dir() else []


def _peer_admission(settings_home: Path, monkeypatch, owner: str):
    """One non-blocking admission attempt of ``owner`` on the settings home worktree."""
    from coordinator_core.testing import suite_admission

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings_home))
    key = suite_admission.resource_key(Path(settings_home))
    return suite_admission.held(
        owner, "peer-suite", resources=key, job_type=suite_admission.job_type(key, "t"),
        pid=os.getpid(), timeout=0,
    )


def _wait_then_release(tmp_path, monkeypatch):
    """Hold the mutex as a peer, start `--wait` as session sess-w, release; return the exited wait."""
    from coordinator_core.testing import suite_mutex

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    for var in ("CLAUDE_SESSION_ID", "COORDINATOR_SESSION_ID"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-peer")
    assert suite_mutex.acquire("sess-peer", "peer-suite") is True

    env = _base_env(tmp_path)
    env["CLAUDE_CODE_SESSION_ID"] = "sess-w"
    waiter = subprocess.Popen(
        [sys.executable, str(_WRAPPER), "--wait", "--wait-timeout", "30"],
        cwd=str(tmp_path), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    deadline = time.monotonic() + 15
    while not _queue_names(tmp_path) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _queue_names(tmp_path), "--wait never took a ticket"
    assert waiter.poll() is None, "--wait returned while the mutex was held"
    suite_mutex.release("sess-peer")
    waiter.communicate(timeout=30)
    assert waiter.returncode == 0
    return suite_mutex


def test_wait_then_run_keeps_its_place_ahead_of_a_releasers_retry(tmp_path, monkeypatch):
    suite_mutex = _wait_then_release(tmp_path, monkeypatch)

    # --wait has exited, so only the adoptable ticket stands between the peer and the worktree's lock.
    assert len(_queue_names(tmp_path)) == 1
    with _peer_admission(tmp_path, monkeypatch, "sess-peer") as refused:
        assert refused.admitted is False
    assert len(_queue_names(tmp_path)) == 1

    with _peer_admission(tmp_path, monkeypatch, "sess-w") as adopted:
        assert adopted.admitted is True
        assert _queue_names(tmp_path) == []
    assert suite_mutex.holder(path=_lock_dir(tmp_path)) is None


def test_unadopted_wait_ticket_expires_after_the_grace(tmp_path, monkeypatch):
    suite_mutex = _wait_then_release(tmp_path, monkeypatch)
    with _peer_admission(tmp_path, monkeypatch, "sess-peer") as refused:
        assert refused.admitted is False

    monkeypatch.setattr(suite_mutex, "_TICKET_ADOPT_GRACE_SECS", 0.0)
    time.sleep(0.05)
    with _peer_admission(tmp_path, monkeypatch, "sess-peer") as admitted:
        assert admitted.admitted is True
    assert _queue_names(tmp_path) == []


def test_wait_ticket_is_a_broad_ticket_in_the_admission_queue(tmp_path, monkeypatch):
    suite_mutex = _wait_then_release(tmp_path, monkeypatch)
    qdir = suite_mutex._queue_dir(_admission_queue(tmp_path))
    ((_, meta),) = suite_mutex._live_tickets(qdir)
    assert meta["owner"] == "sess-w" and meta["adoptable"] is True and meta["kind"] == "broad"
    assert _queue_names(tmp_path) != [] and not suite_mutex._queue_dir(_lock_dir(tmp_path)).exists()


def test_timed_out_wait_drops_its_ticket(tmp_path):
    env = _base_env(tmp_path)
    holder = threading.Thread(
        target=lambda: _run(
            ["--", sys.executable, "-c", "import time; time.sleep(3.0)"], env=env, timeout=30,
        )
    )
    holder.start()
    deadline = time.monotonic() + 15
    while not _lock_dir(tmp_path).exists() and time.monotonic() < deadline:
        time.sleep(0.05)

    result = _run(["--wait", "--wait-timeout", "0.5"], env=env, timeout=30)
    holder.join(timeout=30)

    assert result.returncode == 1
    assert _queue_names(tmp_path) == []


@pytest.mark.parametrize(
    "args",
    [
        ["--wait", "--", "true"],
        ["--wait", "--max-runtime", "5"],
        ["--wait", "--wait-timeout", "soon"],
        ["--wait", "--wait-timeout"],
        ["--wait", "--wait-timeout", "-1"],
    ],
)
def test_wait_rejects_malformed_invocations(tmp_path, args):
    result = _run(args, env=_base_env(tmp_path))
    assert result.returncode == 2
    assert "--wait" in result.stderr


_GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {**os.environ, **_GIT_ENV}
    (repo / "tracked.py").write_text("x = 1\n")
    for args in (["init", "-q"], ["add", "tracked.py"], ["commit", "-q", "-m", "init"]):
        git_setup.run(
            ["git", *args], cwd=repo, env=env, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    return repo


def _run_in(repo: Path, args, *, env, stdout=subprocess.PIPE, timeout=60):
    return subprocess.run(
        [sys.executable, str(_WRAPPER)] + args,
        cwd=str(repo), env=env, stdout=stdout, stderr=subprocess.PIPE,
        timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


_RECORD_FIELDS = (
    "schema", "repo_root", "collection", "command", "head_sha", "started_at", "ended_at",
    "dirty_paths", "duration_s", "exit_code", "outcome", "serialized", "log",
    "log_truncated", "failed_ids",
)


def test_two_unmeasured_checkouts_overlap(tmp_path):
    """Two wrapper runs with no measured peak, in different git checkouts, run at the same time."""
    import psutil

    from coordinator_core.testing import suite_admission

    share = suite_admission.UNKNOWN_RUN_RAM_MB * 2**20
    if suite_admission.unmeasured_slot_count() < 2 or psutil.virtual_memory().available < 2.5 * share:
        pytest.skip("this box cannot hold two unmeasured suites right now")
    env = _base_env(tmp_path / "home")
    script = (
        "import pathlib, sys, time\n"
        "mine, other, out = (pathlib.Path(a) for a in sys.argv[1:4])\n"
        "start = time.time()\n"
        "mine.write_text('up')\n"
        "while not other.exists() and time.time() - start < 20:\n"
        "    time.sleep(0.05)\n"
        "out.write_text('%r %r' % (start, time.time()))\n"
    )
    repos = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        repos.append(_make_repo(tmp_path / name))
    marks = [tmp_path / "mark-one", tmp_path / "mark-two"]
    stamps = [tmp_path / "stamp-one", tmp_path / "stamp-two"]
    procs = [
        subprocess.Popen(
            [sys.executable, str(_WRAPPER), "--", sys.executable, "-c", script,
             str(marks[i]), str(marks[1 - i]), str(stamps[i])],
            cwd=str(repos[i]), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        for i in range(2)
    ]
    try:
        errors = [p.communicate(timeout=90)[1] for p in procs]
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
    assert [p.returncode for p in procs] == [0, 0], errors
    (s1, e1), (s2, e2) = (tuple(map(float, f.read_text().split())) for f in stamps)
    assert s1 < e2 and s2 < e1


def test_two_consecutive_runs_leave_current_and_previous_records(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    (repo / "tracked.py").write_text("x = 2\n")
    first = _run_in(repo, ["--collection", "unit", "--", sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'one\\n')"], env=env)
    second = _run_in(
        repo, ["--collection", "unit", "--", sys.executable, "-c", "import sys; sys.exit(3)"], env=env
    )
    assert first.returncode == 0, first.stderr
    assert second.returncode == 3, second.stderr
    swallowed = (first.stderr + second.stderr).decode("utf-8", "replace")
    assert "not written" not in swallowed, swallowed
    rec = repo / ".coordinator-local" / "suite-runs" / "unit"
    cur = json.loads((rec / "current.json").read_text())
    prev = json.loads((rec / "previous.json").read_text())
    for body in (cur, prev):
        assert set(_RECORD_FIELDS) <= set(body)
        assert len(body["head_sha"]) == 40
        assert body["dirty_paths"] == ["tracked.py"]
        assert body["collection"] == "unit"
        assert body["serialized"] is True
        assert body["log_truncated"] is False
    assert (cur["outcome"], cur["exit_code"]) == ("fail", 3)
    assert (prev["outcome"], prev["exit_code"]) == ("pass", 0)
    assert (rec / "previous.log").read_bytes() == b"one\n"
    assert not list(rec.glob("*.tmp"))


def test_log_bytes_identical_with_wrapper_stdout_piped_or_file(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    # Raw byte writes: text-mode stdout translates "\n" to "\r\n" on Windows, which
    # would make the byte-identity assertions below measure the child, not the wrapper.
    child = (
        "import sys, time\n"
        "sys.stdout.buffer.write(b'out-a\\n'); sys.stdout.flush(); time.sleep(0.3)\n"
        "sys.stderr.buffer.write(b'err-a\\n'); sys.stderr.flush(); time.sleep(0.3)\n"
        "sys.stdout.buffer.write(b'out-b\\n')\n"
    )
    argv = ["--collection", "pipe", "--", sys.executable, "-c", child]
    rec = repo / ".coordinator-local" / "suite-runs" / "pipe"

    piped = _run_in(repo, argv, env=env)
    assert piped.returncode == 0, piped.stderr
    piped_log = (rec / "current.log").read_bytes()

    out_file = tmp_path / "wrapper-stdout.txt"
    with open(out_file, "wb") as handle:
        redirected = _run_in(repo, argv, env=env, stdout=handle)
    assert redirected.returncode == 0, redirected.stderr
    file_log = (rec / "current.log").read_bytes()

    assert piped_log == file_log
    assert b"out-a\n" in piped_log and b"err-a\n" in piped_log and b"out-b\n" in piped_log
    assert piped.stdout == out_file.read_bytes() == b"out-a\nout-b\n"


@pytest.mark.skipif(sys.platform == "win32", reason="os.fork double-fork orphan is POSIX-only")
@pytest.mark.deliberate_wall_clock(
    reason="a max-runtime kill plus a bounded tee join are wall-clock bounds by definition"
)
def test_grandchild_holding_the_pipe_does_not_hang_the_wrapper(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    gc_pid = tmp_path / "gc.pid"
    # Double fork: the orphaned grandchild is no longer a descendant, so the
    # process-tree kill misses it while it still holds the inherited pipe write ends.
    # It ignores SIGINT so the ceiling's group interrupt cannot end it either.
    child = (
        "import os, sys, pathlib, time, signal\n"
        "if os.fork() == 0:\n"
        "    if os.fork() == 0:\n"
        "        os.setsid()\n"
        "        signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "        pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "        time.sleep(15)\n"
        "    os._exit(0)\n"
        "time.sleep(60)\n"
    )
    started = time.monotonic()
    result = _run_in(
        repo,
        ["--collection", "gc", "--max-runtime", "2", "--", sys.executable, "-c", child, str(gc_pid)],
        env=env, timeout=45,
    )
    elapsed = time.monotonic() - started
    assert result.returncode == 124, result.stderr
    assert elapsed < 14
    body = json.loads((repo / ".coordinator-local" / "suite-runs" / "gc" / "current.json").read_text())
    assert body["outcome"] == "timeout"
    assert body["log_truncated"] is True


def test_collection_must_be_a_slug(tmp_path):
    result = _run(["--collection", "Bad Name", "--", sys.executable, "-c", "pass"], env=_base_env(tmp_path))
    assert result.returncode == 2
    assert "--collection" in result.stderr


_COUNTER_CHILD = (
    "import sys, time\n"
    "time.sleep(0.3)\n"
    "open(sys.argv[1], 'a').write('x')\n"
    "sys.exit(int(sys.argv[2]) if len(sys.argv) > 2 else 0)\n"
)


def _counter_setup(tmp_path: Path):
    repo = _make_repo(tmp_path)
    # A python stub is an unclassifiable runner footprint; declaring the repo's fast tier
    # scoped lets the real gate pass it, so only the Tier-U shapes below are refused.
    (repo / "coordinator.local.md").write_text("---\nfast_tier_shape: scoped\n---\n")
    (repo / "child.py").write_text(_COUNTER_CHILD)
    # Committed: an untracked source file makes every record non-fresh.
    env = {**os.environ, **_GIT_ENV}
    for args in (["add", "child.py", "coordinator.local.md"], ["commit", "-q", "-m", "stub"]):
        git_setup.run(
            ["git", *args], cwd=repo, env=env, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    counter = tmp_path / "counter.txt"
    counter.write_text("")
    return repo, [sys.executable, "child.py", str(counter)], counter


def _current(repo: Path, collection: str = "reuse") -> Path:
    return repo / ".coordinator-local" / "suite-runs" / collection / "current.json"


def _reuse_args(cmd, collection: str = "reuse"):
    return ["--collection", collection, "--reuse-fresh", "--", *cmd]


def test_reuse_fresh_hit_spawns_nothing_and_leaves_record_untouched(tmp_path):
    repo, cmd, counter = _counter_setup(tmp_path)
    env = _base_env(tmp_path / "home")
    first = _run_in(repo, _reuse_args(cmd), env=env)
    assert first.returncode == 0, first.stderr
    assert counter.read_text() == "x"
    assert b"suite-run: ran reuse@" in first.stderr
    before = _current(repo).read_bytes()
    second = _run_in(repo, _reuse_args(cmd), env=env)
    assert second.returncode == 0, second.stderr
    assert counter.read_text() == "x"
    assert b"suite-run: reused reuse@" in second.stderr
    assert b"outcome=pass" in second.stderr
    assert _current(repo).read_bytes() == before


def test_reuse_fresh_hit_on_a_failing_record_exits_with_its_code(tmp_path):
    repo, cmd, counter = _counter_setup(tmp_path)
    env = _base_env(tmp_path / "home")
    failing = [*cmd, "3"]
    assert _run_in(repo, _reuse_args(failing), env=env).returncode == 3
    again = _run_in(repo, _reuse_args(failing), env=env)
    assert again.returncode == 3
    assert counter.read_text() == "x"
    assert b"outcome=fail" in again.stderr


def test_reuse_fresh_command_mismatch_runs_once_and_rewrites_current(tmp_path):
    repo, cmd, counter = _counter_setup(tmp_path)
    env = _base_env(tmp_path / "home")
    assert _run_in(repo, _reuse_args(cmd), env=env).returncode == 0
    started = json.loads(_current(repo).read_text())["started_at"]
    time.sleep(1.1)
    other = [*cmd, "0"]
    result = _run_in(repo, _reuse_args(other), env=env)
    assert result.returncode == 0, result.stderr
    assert counter.read_text() == "xx"
    body = json.loads(_current(repo).read_text())
    assert body["started_at"] != started
    assert body["command"][1:] == other[1:]


def test_reuse_fresh_stale_record_runs_once(tmp_path):
    repo, cmd, counter = _counter_setup(tmp_path)
    env = _base_env(tmp_path / "home")
    assert _run_in(repo, _reuse_args(cmd), env=env).returncode == 0
    (repo / "tracked.py").write_text("x = 99\n")
    result = _run_in(repo, _reuse_args(cmd), env=env)
    assert result.returncode == 0, result.stderr
    assert counter.read_text() == "xx"
    assert b"suite-run: ran" in result.stderr


def test_reuse_fresh_gate_sees_quoted_argv_and_refuses_ungranted(tmp_path):
    repo, cmd, counter = _counter_setup(tmp_path)
    env = _base_env(tmp_path / "home")
    result = _run_in(
        repo,
        _reuse_args([sys.executable, "-m", "pytest", "-m", "not docs"]),
        env=env,
    )
    assert result.returncode == 77, result.stderr
    assert not _current(repo).exists()


def _in_process_main(module, monkeypatch, repo: Path, args):
    monkeypatch.chdir(repo)
    return module.main(args)


def test_reuse_fresh_gate_refusal_exits_77_without_spawning(tmp_path, monkeypatch):
    repo, cmd, counter = _counter_setup(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    module = _load_wrapper_module()
    seen = []

    def refuse(text, **kwargs):
        seen.append(text)
        from coordinator_core.session.tier_u_gate import TierUGateResult

        return TierUGateResult(proceed=False, refusal_message="refused-by-gate")

    monkeypatch.setattr(module, "enforce_tier_u_gate", refuse)
    assert _in_process_main(module, monkeypatch, repo, _reuse_args(cmd)) == 77
    assert seen and seen[0].startswith(shlex.quote(cmd[0]))
    assert counter.read_text() == ""


def test_reuse_fresh_held_mutex_exits_75_with_wait_advice(tmp_path, monkeypatch, capfd):
    repo, cmd, counter = _counter_setup(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    module = _load_wrapper_module()
    monkeypatch.setattr(module.suite_mutex, "holder", lambda *a, **k: {"owner": "peer"})
    assert _in_process_main(module, monkeypatch, repo, _reuse_args(cmd)) == 75
    assert "--wait" in capfd.readouterr().err
    assert counter.read_text() == ""


def test_contended_acquire_timeout_refuses_exit_75_and_never_runs_child(
    tmp_path, monkeypatch, capfd
):
    repo, cmd, counter = _counter_setup(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    module = _load_wrapper_module()
    monkeypatch.setattr(module.suite_mutex, "holder", lambda *a, **k: {"owner": "peer-x"})
    monkeypatch.setattr(module.suite_mutex, "acquire", lambda *a, **k: False)
    monkeypatch.setattr(module.suite_mutex, "MUTEX_WAIT_SECS", 0.3)
    assert _in_process_main(module, monkeypatch, repo, ["--", *cmd]) == 75
    err = capfd.readouterr().err
    assert "peer-x" in err and "--wait" in err
    assert "proceeding unserialized" not in err
    time.sleep(0.6)
    assert counter.read_text() == ""


def test_queue_timeout_refusal_reports_position_and_the_newer_admit_ahead(
    tmp_path, monkeypatch, capfd
):
    from coordinator_core.testing import suite_admission, suite_mutex

    repo, cmd, counter = _counter_setup(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    module = _load_wrapper_module()
    key = suite_admission.resource_key(repo)
    assert suite_mutex.acquire("peer-x", "peer-suite", path=suite_mutex.lock_path(key[0])) is True
    queue = suite_admission.admission_queue_path(key[0])
    newer = threading.Timer(
        0.1, lambda: suite_mutex.record_admission(queue, owner="newer-scoped", pid=4242, kind="scoped")
    )
    monkeypatch.setattr(module.suite_mutex, "MUTEX_WAIT_SECS", 0.6)
    newer.start()
    try:
        assert _in_process_main(module, monkeypatch, repo, ["--", *cmd]) == 75
    finally:
        newer.join()
        suite_mutex.release("peer-x", path=suite_mutex.lock_path(key[0]))
    err = capfd.readouterr().err
    assert "queue position" in err and "admitted ahead" in err
    assert "newer-scoped pid 4242 scoped" in err
    assert counter.read_text() == ""


def test_wait_timeout_prints_queue_position_and_admitted_ahead(tmp_path, monkeypatch, capfd):
    from coordinator_core.testing import suite_admission, suite_mutex

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    module = _load_wrapper_module()
    monkeypatch.chdir(tmp_path)
    key = suite_admission.resource_key(Path.cwd())
    lock = suite_mutex.lock_path(key[0])
    assert suite_mutex.acquire("peer-x", "peer-suite", path=lock) is True
    queue = suite_admission.admission_queue_path(key[0])
    newer = threading.Timer(
        0.1, lambda: suite_mutex.record_admission(queue, owner="newer-scoped", pid=4242, kind="scoped")
    )
    newer.start()
    try:
        assert module._wait_for_free(0.5, "sess-w") == 1
    finally:
        newer.join()
        suite_mutex.release("peer-x", path=lock)
    err = capfd.readouterr().err
    assert "queue position 1 of 1" in err
    assert "admitted ahead since queued: newer-scoped pid 4242 scoped" in err
    assert not suite_mutex._queue_dir(queue).exists() or suite_mutex._live_tickets(suite_mutex._queue_dir(queue)) == []


def test_reuse_fresh_lost_acquire_race_kills_the_unrun_child_and_exits_75(
    tmp_path, monkeypatch
):
    repo, cmd, counter = _counter_setup(tmp_path)
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    module = _load_wrapper_module()
    monkeypatch.setattr(module.suite_mutex, "holder", lambda *a, **k: None)
    timeouts = []

    def lose(owner, cmd_str, timeout=0.0, **kwargs):
        timeouts.append(timeout)
        return False

    monkeypatch.setattr(module.suite_mutex, "acquire", lose)
    assert _in_process_main(module, monkeypatch, repo, _reuse_args(cmd)) == 75
    assert timeouts == [0.0]
    time.sleep(0.6)
    assert counter.read_text() == ""
    assert not _current(repo).exists()


def _last_pair(repo: Path, name: str):
    out = repo / "state" / "test-runs"
    return (out / f"{name}-last.txt"), json.loads((out / f"{name}-last.json").read_text())


def test_pass_and_fail_runs_overwrite_the_last_run_pair_with_ansi_stripped_text(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    ok = _run_in(
        repo, ["--collection", "lr", "--", sys.executable, "-c", "print('\\x1b[31mred\\x1b[0m one')"],
        env=env,
    )
    assert ok.returncode == 0, ok.stderr
    txt, summary = _last_pair(repo, "lr")
    assert txt.read_text() == "red one\n"
    assert summary["exit"] == 0 and len(summary["sha"]) == 40

    bad = _run_in(
        repo, ["--collection", "lr", "--", sys.executable, "-c", "import sys; print('two'); sys.exit(3)"],
        env=env,
    )
    assert bad.returncode == 3, bad.stderr
    txt, summary = _last_pair(repo, "lr")
    assert txt.read_text() == "two\n"
    assert summary["exit"] == 3
    assert {"sha", "branch", "started_at", "duration_s", "exit", "counts", "failing"} <= set(summary)


def test_timeout_run_leaves_the_last_run_pair(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    result = _run_in(
        repo,
        ["--collection", "to", "--max-runtime", "2", "--", sys.executable, "-c",
         "import time; print('started', flush=True); time.sleep(300)"],
        env=env, timeout=90,
    )
    assert result.returncode == 124, result.stderr
    txt, summary = _last_pair(repo, "to")
    assert summary["exit"] == 124
    assert "started" in txt.read_text()


def test_absent_collection_names_the_suite_from_label_or_command(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    py = Path(sys.executable).name.lower().removesuffix(".exe")
    assert _run_in(repo, ["--owner-label", "My Label!", "--", sys.executable, "-c", "pass"], env=env).returncode == 0
    _last_pair(repo, "my-label")
    assert _run_in(repo, ["--", sys.executable, "-c", "pass"], env=env).returncode == 0
    _last_pair(repo, py)


def test_default_collection_is_a_valid_deterministic_slug():
    module = _load_wrapper_module()
    assert module._default_collection(None, ["pnpm", "run", "tier:fast"]) == "pnpm-run-tier-fast"
    assert module._default_collection(None, ["/x/Python.EXE", "-c", "print(1)"]) == "python"
    assert module._default_collection("Release Gate", ["x"]) == "release-gate"
    assert module._default_collection(None, ["--", "-x"]) == "default"


def test_ceiling_dumps_the_tree_before_it_kills(tmp_path):
    """The pre-kill stack dump is the kill path's first act, so a ceiling kill always leaves stacks.

    2026-11-02: a fast tier was killed at 99% with no worker dumps because the
    dump was an operator step; the controller's own stack (idle in loop_once)
    named nothing.
    """
    wrapper = _load_wrapper_module()
    order = []
    proc = mock.Mock()
    proc.wait.side_effect = subprocess.TimeoutExpired("x", 0.25)
    with mock.patch.object(wrapper, "_dump_process_tree", lambda p: order.append("dump")), \
         mock.patch.object(wrapper, "_kill_process_tree", lambda p, *_: order.append("kill") or 1):
        assert wrapper._wait_interruptible(proc, max_runtime=0.01) == 124
    assert order == ["dump", "kill"]


def _declare_ceiling(repo: Path, body: str) -> None:
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".coordinator").mkdir(exist_ok=True)
    (repo / ".coordinator" / "suite-mutex.json").write_text(body, encoding="utf-8")


def test_repo_declared_ceiling_is_the_default_and_walks_up_from_a_subdir(tmp_path):
    wrapper = _load_wrapper_module()
    repo = tmp_path / "repo"
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    _declare_ceiling(repo, '{"max_runtime_secs": 7200}')
    assert wrapper._repo_default_max_runtime(str(sub)) == 7200.0
    _declare_ceiling(repo, '{"max_runtime_secs": 0}')
    assert wrapper._repo_default_max_runtime(str(sub)) == 0.0


def test_undeclared_or_malformed_repo_config_keeps_the_global_default(tmp_path):
    wrapper = _load_wrapper_module()
    bare = tmp_path / "bare"
    (bare / ".git").mkdir(parents=True)
    assert wrapper._repo_default_max_runtime(str(bare)) == wrapper._DEFAULT_MAX_RUNTIME_SECS
    bodies = ("not json", '{"max_runtime_secs": -5}', '{"max_runtime_secs": "x"}', "[]")
    for index, body in enumerate(bodies):
        broken = tmp_path / f"broken{index}"
        _declare_ceiling(broken, body)
        assert wrapper._repo_default_max_runtime(str(broken)) == wrapper._DEFAULT_MAX_RUNTIME_SECS


def test_parse_args_uses_repo_ceiling_and_max_runtime_overrides_it(tmp_path, monkeypatch):
    wrapper = _load_wrapper_module()
    repo = tmp_path / "repo"
    _declare_ceiling(repo, '{"max_runtime_secs": 7200}')
    monkeypatch.chdir(repo)
    assert wrapper._parse_args(["--", "x"])[2] == 7200.0
    assert wrapper._parse_args(["--max-runtime", "10", "--", "x"])[2] == 10.0
    assert wrapper._parse_args(["--max-runtime", "0", "--", "x"])[2] == 0.0


def test_kill_message_says_advancing_when_tree_cpu_grew(capsys):
    wrapper = _load_wrapper_module()
    proc = mock.Mock()
    proc.wait.side_effect = subprocess.TimeoutExpired("x", 0.25)
    cpu = iter([1.0, 9.0])
    with mock.patch.object(wrapper, "_tree_cpu_secs", lambda p: next(cpu)), \
         mock.patch.object(wrapper, "_dump_process_tree", lambda p: None), \
         mock.patch.object(wrapper, "_kill_process_tree", lambda p, *_: 1):
        assert wrapper._wait_interruptible(proc, max_runtime=0.3) == 124
    err = capsys.readouterr().err
    assert "STILL ADVANCING" in err and "cannot tell" not in err


def test_kill_message_says_not_advancing_when_tree_cpu_flat(capsys):
    wrapper = _load_wrapper_module()
    proc = mock.Mock()
    proc.wait.side_effect = subprocess.TimeoutExpired("x", 0.25)
    with mock.patch.object(wrapper, "_tree_cpu_secs", lambda p: 3.0), \
         mock.patch.object(wrapper, "_dump_process_tree", lambda p: None), \
         mock.patch.object(wrapper, "_kill_process_tree", lambda p, *_: 1):
        assert wrapper._wait_interruptible(proc, max_runtime=0.3) == 124
    assert "NOT advancing" in capsys.readouterr().err


def test_dump_without_py_spy_reports_and_does_not_raise(tmp_path, capsys):
    wrapper = _load_wrapper_module()
    with mock.patch.object(wrapper.shutil, "which", return_value=None):
        wrapper._dump_process_tree(mock.Mock(pid=os.getpid()))
    assert "py-spy not on PATH" in capsys.readouterr().err


#: Most wall-clock seconds the pre-kill dump may add before the kill, however many processes the tree holds.
_DUMP_TOTAL_BUDGET_SECS = 30


@pytest.mark.designed_red
def test_pre_kill_dump_is_bounded_in_total_for_a_wide_process_tree(tmp_path):
    """The ceiling kill must land within a fixed time of the ceiling: the dump's worst case is a
    per-process timeout summed over every process in the tree, so a wide xdist tree holds the mutex
    for minutes past --max-runtime (example-game-repo pytest pid 34556 held it past 300s)."""
    wrapper = _load_wrapper_module()
    parent = mock.Mock(pid=1)
    parent.children.return_value = [mock.Mock(pid=100 + i) for i in range(24)]
    timeouts = []

    def fake_run(argv, **kwargs):
        timeouts.append(kwargs.get("timeout"))
        return mock.Mock(stdout="", stderr="")

    with mock.patch.object(wrapper, "psutil", _PsutilWithProcess(wrapper.psutil, parent)), \
         mock.patch.object(wrapper.shutil, "which", return_value="py-spy"), \
         mock.patch.object(wrapper.subprocess, "run", fake_run):
        wrapper._dump_process_tree(mock.Mock(pid=1))
    assert timeouts, "the dump ran no py-spy"
    assert sum(t for t in timeouts if t) <= _DUMP_TOTAL_BUDGET_SECS


def test_pre_kill_dump_of_a_small_tree_still_dumps_every_process(tmp_path):
    wrapper = _load_wrapper_module()
    parent = mock.Mock(pid=1)
    parent.children.return_value = [mock.Mock(pid=2), mock.Mock(pid=3)]
    dumped = []

    def fake_run(argv, **kwargs):
        dumped.append(argv[-1])
        return mock.Mock(stdout="", stderr="")

    with mock.patch.object(wrapper, "psutil", _PsutilWithProcess(wrapper.psutil, parent)), \
         mock.patch.object(wrapper.shutil, "which", return_value="py-spy"), \
         mock.patch.object(wrapper.subprocess, "run", fake_run):
        wrapper._dump_process_tree(mock.Mock(pid=1))
    assert dumped == ["1", "2", "3"]


def test_wrapper_refreshes_the_lock_heartbeat_while_the_child_runs(tmp_path, monkeypatch):
    """Heartbeat is written by the wrapper's process: every beat is a call on the
    lock the wrapper holds, and the lock carries `heartbeat_at` mid-run."""
    home = tmp_path / "home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.chdir(tmp_path)
    module = _load_wrapper_module()
    monkeypatch.setattr(module.suite_mutex, "HEARTBEAT_INTERVAL_SECS", 0.05)
    beats, seen_meta = [], []
    real_touch = module.suite_mutex.touch_heartbeat

    def spy(owner, *, path=None):
        beats.append(owner)
        ok = real_touch(owner, path=path)
        meta = _lock_dir(home, tmp_path) / "meta.json"
        if meta.exists():
            seen_meta.append(json.loads(meta.read_text()))
        return ok

    monkeypatch.setattr(module.suite_mutex, "touch_heartbeat", spy)
    assert module.main(["--", sys.executable, "-c", "import time; time.sleep(1)"]) == 0
    assert len(beats) >= 3
    assert any("heartbeat_at" in m for m in seen_meta)
    assert not _lock_dir(home, tmp_path).exists()


class _FakeKernel32:
    def __init__(self, fail_on=None):
        self.calls, self.fail_on, self.flags = [], fail_on, None

    def _ret(self, name, ok=1):
        self.calls.append(name)
        return 0 if name == self.fail_on else ok

    def CreateJobObjectW(self, attrs, name):
        return self._ret("CreateJobObjectW", 99)

    def SetInformationJobObject(self, job, info_class, ref, size):
        self.flags = ref._obj.BasicLimitInformation.LimitFlags
        self.info_class = info_class
        return self._ret("SetInformationJobObject")

    def AssignProcessToJobObject(self, job, handle):
        self.assigned = (job, handle)
        return self._ret("AssignProcessToJobObject")

    def CloseHandle(self, handle):
        self.calls.append("CloseHandle")
        return 1


def test_child_is_bound_to_a_kill_on_close_job_object():
    module = _load_wrapper_module()
    kernel32 = _FakeKernel32()
    child = mock.Mock(_handle=1234)
    before = len(module._JOB_HANDLES)
    assert module._bind_child_to_wrapper_lifetime(child, kernel32=kernel32) is True
    assert kernel32.flags == module._JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE == 0x2000
    assert kernel32.info_class == 9
    assert kernel32.assigned == (99, 1234)
    assert len(module._JOB_HANDLES) == before + 1
    module._JOB_HANDLES.pop()


@pytest.mark.parametrize("failing", ["CreateJobObjectW", "SetInformationJobObject", "AssignProcessToJobObject"])
def test_a_failed_job_object_step_leaves_no_job_handle(failing):
    module = _load_wrapper_module()
    kernel32 = _FakeKernel32(fail_on=failing)
    before = len(module._JOB_HANDLES)
    assert module._bind_child_to_wrapper_lifetime(mock.Mock(_handle=1), kernel32=kernel32) is False
    assert len(module._JOB_HANDLES) == before


@pytest.mark.parametrize("binding_error", [None, OSError("assignment interrupted")])
def test_windows_job_assignment_failure_reaps_the_suspended_child(monkeypatch, capsys, binding_error):
    module = _load_wrapper_module()
    monkeypatch.setattr(module.sys, "platform", "win32")
    child = mock.Mock()
    launch = mock.Mock(return_value=child)
    bind = mock.Mock(return_value=False, side_effect=binding_error)
    held = mock.Mock(side_effect=AssertionError("uncontained launch reached admission"))
    monkeypatch.setattr(module.subprocess, "Popen", launch)
    monkeypatch.setattr(module.suite_run_record, "repo_root_for", lambda _: None)
    monkeypatch.setattr(module, "_bind_child_to_wrapper_lifetime", bind)
    monkeypatch.setattr(module.suite_mutex, "held", held)

    assert module.main(["--", sys.executable, "-c", "pass"]) == 125
    assert launch.call_args.kwargs["creationflags"] & 0x4  # CREATE_SUSPENDED
    bind.assert_called_once_with(child)
    held.assert_not_called()
    child.kill.assert_called_once_with()
    child.wait.assert_called_once()
    assert "could not assign the child to a Windows Job Object" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows job API")
@pytest.mark.parametrize("failure", ["terminate", "query", "active"])
def test_windows_timeout_records_unconfirmed_job_cleanup(tmp_path, monkeypatch, capsys, failure):
    import ctypes

    module = _load_wrapper_module()
    child = mock.Mock(pid=1234, _suite_mutex_job=99)
    child.wait.side_effect = subprocess.TimeoutExpired("child", 0.25)
    child.poll.return_value = 0
    slot = tmp_path / "slot"
    kernel32 = mock.Mock()
    kernel32.TerminateJobObject.return_value = failure != "terminate"

    def query(job, info_class, buffer, size, returned_size):
        assert job == 99 and info_class == 1
        buffer._obj.ActiveProcesses = 1
        return failure != "query"

    kernel32.QueryInformationJobObject.side_effect = query
    monkeypatch.setattr(ctypes.windll, "kernel32", kernel32)
    monkeypatch.setattr(module, "_HARD_KILL_WAIT_SECS", 0)
    monkeypatch.setattr(module, "_live_tree", lambda *args: [])
    monkeypatch.setattr(module, "_tree_cpu_secs", lambda _: None)
    monkeypatch.setattr(module, "_dump_process_tree", lambda _: None)
    monkeypatch.setattr(module.suite_mutex, "lock_path", lambda resource=None: slot)

    assert module._wait_interruptible(child, 0.01, slot_owner="focused-slot") == 124
    [path] = (tmp_path / "suite-mutex-timeouts").glob("timeout-*.json")
    receipt = json.loads(path.read_text(encoding="utf-8"))
    assert receipt["outcome"] == "timeout_cleanup_failed"
    assert receipt["slot"] == str(slot) and receipt["wrapper_pid"] == os.getpid()
    assert "Could not confirm cleanup" in capsys.readouterr().err


@pytest.mark.skipif(sys.platform != "win32", reason="native Windows process creation")
@pytest.mark.deliberate_wall_clock(reason="observe a suspended child held at job assignment")
def test_windows_child_starts_only_after_job_assignment(tmp_path, monkeypatch):
    module = _load_wrapper_module()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "started"
    bind = module._bind_child_to_wrapper_lifetime

    def check_suspended(child):
        with pytest.raises(subprocess.TimeoutExpired):
            child.wait(timeout=0.5)
        assert not marker.exists()
        return bind(child)

    monkeypatch.setattr(module, "_bind_child_to_wrapper_lifetime", check_suspended)
    assert module.main(["--", sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"]) == 0
    assert marker.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX spawn kwargs")
def test_posix_child_gets_its_own_process_group():
    module = _load_wrapper_module()
    kwargs = module._own_tree_popen_kwargs()
    assert kwargs["process_group"] == 0
    assert ("preexec_fn" in kwargs) == sys.platform.startswith("linux")
    assert module._bind_child_to_wrapper_lifetime(mock.Mock()) is False


def test_interrupt_path_kills_the_whole_child_tree(monkeypatch):
    module = _load_wrapper_module()
    killed = []
    monkeypatch.setattr(module, "_kill_process_tree", lambda p, *_: killed.append(p) or 1)
    process = mock.Mock(pid=5)
    process.poll.return_value = 0
    ps_process = mock.Mock()
    # Raise after admission so this exercises cleanup of a running tree.
    monkeypatch.setattr(module, "_bind_child_to_wrapper_lifetime", lambda _: True)
    monkeypatch.setattr(module.suite_run_record, "repo_root_for", lambda _: None)
    monkeypatch.setattr(module.suite_run_reuse, "Tee", mock.Mock(side_effect=KeyboardInterrupt))
    with mock.patch.object(module.subprocess, "Popen", return_value=process), \
         mock.patch.object(module, "psutil", _PsutilWithProcess(module.psutil, ps_process)), \
         mock.patch.object(module.suite_mutex, "held"):
        with pytest.raises(KeyboardInterrupt):
            module.main(["--", sys.executable, "-c", "pass"])
    assert killed == [process]


def test_at_argfile_after_separator_reaches_the_child_verbatim(tmp_path):
    env = _base_env(tmp_path)
    argfile = tmp_path / "tests.args"
    argfile.write_text("a.py::test_x\n", encoding="utf-8")
    out = tmp_path / "argv.json"
    script = "import json, sys, pathlib; pathlib.Path(sys.argv[1]).write_text(json.dumps(sys.argv[2:]))"
    result = _run(
        ["--", sys.executable, "-c", script, str(out), f"@{argfile}", "-q"], env=env
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text()) == [f"@{argfile}", "-q"]


def test_pytest_at_argfile_through_the_wrapper_runs_exactly_the_listed_tests(tmp_path):
    env = _base_env(tmp_path)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text(
        "def test_one():\n    pass\n\ndef test_two():\n    pass\n", encoding="utf-8"
    )
    (suite / "test_b.py").write_text("def test_three():\n    assert False\n", encoding="utf-8")
    argfile = tmp_path / "tests.args"
    argfile.write_text(
        f"{suite / 'test_a.py'}::test_one\n{suite / 'test_a.py'}::test_two\n", encoding="utf-8"
    )
    result = _run(
        [
            "--",
            sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:randomly",
            "--rootdir", str(suite), "-v", f"@{argfile}",
        ],
        env=env,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_a.py::test_one PASSED" in result.stdout
    assert "test_a.py::test_two PASSED" in result.stdout
    assert "test_three" not in result.stdout
    assert "2 passed" in result.stdout


_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX SIGINT/process-group branch")


@_POSIX_ONLY
@pytest.mark.deliberate_wall_clock(
    reason="the ceiling is a wall-clock bound; a hung pytest must be interrupted at it"
)
def test_ceiling_interrupts_pytest_first_so_its_junit_is_flushed(tmp_path):
    """Both sides: the hung run exits 124 AND its junit exists, which only a SIGINT-first kill yields."""
    env = _base_env(tmp_path / "home")
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_slow.py").write_text(
        "import time\n\ndef test_fast():\n    pass\n\ndef test_hangs():\n    time.sleep(120)\n",
        encoding="utf-8",
    )
    junit = tmp_path / "out" / "junit.xml"
    junit.parent.mkdir()
    result = _run(
        [
            "--max-runtime", "20", "--",
            sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-p", "no:randomly",
            "--rootdir", str(suite), f"--junitxml={junit}", str(suite),
        ],
        env=env,
        timeout=120,
    )
    assert result.returncode == 124, (result.stdout, result.stderr)
    assert junit.is_file(), result.stderr
    assert "<testcase" in junit.read_text(encoding="utf-8")
    assert "this is a defect" in result.stderr
    assert f"Flushed junit output: {junit}" in result.stderr


@_POSIX_ONLY
@pytest.mark.deliberate_wall_clock(reason="the wall-clock escalation bound on a SIGINT-ignoring child is the behaviour under test")
def test_kill_tree_interrupts_before_it_terminates_and_still_kills_a_sigint_ignorer(
    tmp_path, monkeypatch
):
    module = _load_wrapper_module()
    monkeypatch.setattr(module, "_INTERRUPT_GRACE_SECS", 3.0)
    handled = tmp_path / "handled"
    polite = (
        "import signal, sys, time, pathlib\n"
        "def h(*a):\n"
        "    pathlib.Path(sys.argv[1]).write_text('sigint')\n"
        "    sys.exit(0)\n"
        "signal.signal(signal.SIGINT, h)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    stubborn = (
        "import signal, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "print('ready', flush=True)\n"
        "time.sleep(60)\n"
    )
    for script, argv_tail in ((polite, [str(handled)]), (stubborn, [])):
        process = subprocess.Popen(
            [sys.executable, "-c", script, *argv_tail], stdout=subprocess.PIPE,
            **module._own_tree_popen_kwargs(),
        )
        assert process.stdout.readline().strip() == b"ready"
        started = time.monotonic()
        module._kill_process_tree(process)
        elapsed = time.monotonic() - started
        process.stdout.close()
        assert process.poll() is not None, "the hard-kill escalation must still end a SIGINT ignorer"
        if script is polite:
            assert handled.read_text() == "sigint"
            assert elapsed < 3.0
        else:
            assert elapsed >= 3.0


def test_interrupt_is_sigint_to_the_group_on_posix_and_ctrl_break_on_windows(monkeypatch):
    module = _load_wrapper_module()
    process = mock.Mock(pid=4242)

    killpg = mock.Mock()
    monkeypatch.setattr(module.sys, "platform", "linux")
    monkeypatch.setattr(module.os, "killpg", killpg, raising=False)
    module._interrupt_tree(process)
    killpg.assert_called_once_with(4242, module.signal.SIGINT)
    process.send_signal.assert_not_called()

    process = mock.Mock(pid=4242)
    killpg.reset_mock()
    monkeypatch.setattr(module.sys, "platform", "win32")
    monkeypatch.setattr(module.signal, "CTRL_BREAK_EVENT", 1, raising=False)
    module._interrupt_tree(process)
    process.send_signal.assert_called_once_with(1)
    killpg.assert_not_called()


def test_windows_child_gets_its_own_console_process_group(monkeypatch):
    module = _load_wrapper_module()
    monkeypatch.setattr(module.sys, "platform", "win32")
    monkeypatch.setattr(module.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    assert module._own_tree_popen_kwargs()["creationflags"] & 0x200
    assert module._own_tree_popen_kwargs()["creationflags"] & 0x4  # CREATE_SUSPENDED


def test_collected_count_reads_pytest_and_xdist_announcements(tmp_path):
    module = _load_wrapper_module()
    log = tmp_path / "current.log"
    assert module._collected_count(str(log)) is None
    assert module._collected_count(None) is None
    log.write_bytes(b"noise\n\x1b[1mcollected 59 items\x1b[0m\n")
    assert module._collected_count(str(log)) == 59
    log.write_bytes(b"8 workers [5086 items]\n")
    assert module._collected_count(str(log)) == 5086
    log.write_bytes(b"running a build, no count here\n")
    assert module._collected_count(str(log)) is None


def test_count_ceiling_scales_with_the_run_and_is_floored():
    module = _load_wrapper_module()
    assert module._count_ceiling_secs(1) == module._CEILING_MIN_SECS
    assert module._count_ceiling_secs(38_860) == module._RECORD_CEILING_CAP_SECS
    big = module._count_ceiling_secs(5000)
    assert big == module._CEILING_BASE_SECS + 5000 * module._CEILING_SECS_PER_TEST
    assert big > module._DEFAULT_MAX_RUNTIME_SECS


@pytest.mark.deliberate_wall_clock(reason="the run finishing inside a wall-clock ceiling derived from the log count is the behaviour under test")
def test_ceiling_is_derived_from_the_log_count_not_the_fixed_fallback(tmp_path, monkeypatch, capsys):
    module = _load_wrapper_module()
    monkeypatch.setattr(module, "_CEILING_MIN_SECS", 0.0)
    monkeypatch.setattr(module, "_CEILING_BASE_SECS", 0.0)
    monkeypatch.setattr(module, "_CEILING_SECS_PER_TEST", 0.0005)
    log = tmp_path / "current.log"
    log.write_bytes(b"collected 400 items\n")
    proc = mock.Mock()
    proc.wait.side_effect = subprocess.TimeoutExpired("x", 0.25)
    with mock.patch.object(module, "_dump_process_tree", lambda p: None), \
         mock.patch.object(module, "_kill_process_tree", lambda p, *_: 1):
        started = time.monotonic()
        assert module._wait_interruptible(
            proc, max_runtime=3600.0, log_path=str(log), derive_ceiling=True
        ) == module._MAX_RUNTIME_EXIT_CODE
        assert time.monotonic() - started < 30
    assert "derived from 400 collected tests" in capsys.readouterr().err

    with mock.patch.object(module, "_dump_process_tree", lambda p: None), \
         mock.patch.object(module, "_kill_process_tree", lambda p, *_: 1):
        module._wait_interruptible(proc, max_runtime=0.3, log_path=str(log), derive_ceiling=False)
    assert "derived from" not in capsys.readouterr().err


def test_ceiling_hit_is_a_defect_report_naming_the_missing_junit(tmp_path, capsys):
    module = _load_wrapper_module()
    proc = mock.Mock()
    proc.wait.side_effect = subprocess.TimeoutExpired("x", 0.25)
    junit = tmp_path / "never.xml"
    with mock.patch.object(module, "_dump_process_tree", lambda p: None), \
         mock.patch.object(module, "_kill_process_tree", lambda p, *_: 1):
        assert module._wait_interruptible(proc, max_runtime=0.01, junit_path=str(junit)) == 124
    err = capsys.readouterr().err
    assert "with-suite-mutex: this is a defect" in err
    assert "No junit was written" in err and str(junit) in err


def test_junit_report_ignores_a_stale_file_and_names_a_fresh_one(tmp_path):
    module = _load_wrapper_module()
    junit = tmp_path / "j.xml"
    junit.write_text("<x/>")
    assert f"Flushed junit output: {junit}" in module._junit_report(str(junit), time.time() - 5)
    os.utime(junit, (1_000_000, 1_000_000))
    assert "No junit was written" in module._junit_report(str(junit), time.time() - 5)
    assert "no --junitxml" in module._junit_report(None, 0.0)


def test_junit_path_comes_from_the_commands_own_argument():
    module = _load_wrapper_module()
    assert module._junit_path_from(["pytest", "--junitxml=a/b.xml"]) == "a/b.xml"
    assert module._junit_path_from(["pytest", "--junitxml", "c.xml", "-q"]) == "c.xml"
    assert module._junit_path_from(["pytest", "--junit-xml=d.xml"]) == "d.xml"
    assert module._junit_path_from(["pytest", "-q"]) is None
    assert module._junit_path_from(["pytest", "--junitxml"]) is None


def test_main_derives_the_ceiling_only_when_no_max_runtime_is_given(tmp_path, monkeypatch):
    module = _load_wrapper_module()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.chdir(tmp_path)
    seen = []
    real = module._wait_interruptible

    def _spy(process, max_runtime=0.0, **kwargs):
        seen.append(kwargs["derive_ceiling"])
        return real(process, max_runtime, **kwargs)

    monkeypatch.setattr(module, "_wait_interruptible", _spy)
    child = [sys.executable, "-c", "pass"]
    assert module.main(["--", *child]) == 0
    assert module.main(["--max-runtime", "50", "--", *child]) == 0
    assert module.main(["--max-runtime", str(module._DEFAULT_MAX_RUNTIME_SECS), "--", *child]) == 0
    assert seen == [True, False, False]


def _write_record(repo: Path, collection: str, slot: str, outcome: str, duration) -> None:
    rec = repo / ".coordinator-local" / "suite-runs" / collection
    rec.mkdir(parents=True, exist_ok=True)
    (rec / f"{slot}.json").write_text(json.dumps({"outcome": outcome, "duration_s": duration}))


def test_record_wall_is_the_longest_completed_run_and_ignores_timeouts(tmp_path):
    module = _load_wrapper_module()
    repo = tmp_path / "repo"
    rec = repo / ".coordinator-local" / "suite-runs" / "c"
    assert module._record_wall_secs(rec) is None
    _write_record(repo, "c", "current", "pass", 3.0)
    _write_record(repo, "c", "previous", "fail", 3400.0)
    assert module._record_wall_secs(rec) == 3400.0
    _write_record(repo, "c", "previous", "timeout", 9999.0)
    assert module._record_wall_secs(rec) == 3.0
    _write_record(repo, "c", "current", "pass", "bad")
    assert module._record_wall_secs(rec) is None


def test_record_ceiling_has_headroom_a_floor_and_a_hard_cap():
    module = _load_wrapper_module()
    wall = 3420.0
    ceiling = module._record_ceiling_secs(wall)
    assert wall < ceiling < module._RECORD_CEILING_CAP_SECS
    assert ceiling == module._CEILING_BASE_SECS + wall * module._RECORD_HEADROOM
    assert module._record_ceiling_secs(1.0) == module._CEILING_MIN_SECS
    assert module._record_ceiling_secs(10**9) == module._RECORD_CEILING_CAP_SECS


def test_default_run_with_a_recorded_wall_time_states_a_record_derived_ceiling(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    _write_record(repo, "suitea", "current", "pass", 3420.0)
    result = _run_in(repo, ["--collection", "suitea", "--", sys.executable, "-c", "pass"], env=env)
    err = result.stderr.decode()
    assert result.returncode == 0
    assert "max-runtime ceiling 5430s (derived from the last recorded 3420s run of collection suitea)" in err


def test_no_record_keeps_the_fixed_default_and_explicit_max_runtime_beats_the_record(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    bare = _run_in(repo, ["--collection", "none", "--", sys.executable, "-c", "pass"], env=env)
    assert "max-runtime ceiling 2700s;" in bare.stderr.decode()
    _write_record(repo, "suiteb", "current", "pass", 3420.0)
    explicit = _run_in(
        repo, ["--collection", "suiteb", "--max-runtime", "123", "--", sys.executable, "-c", "pass"],
        env=env,
    )
    err = explicit.stderr.decode()
    assert "max-runtime ceiling 123s;" in err and "derived from" not in err


def test_repo_declaration_beats_the_record(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    _declare_ceiling(repo, '{"max_runtime_secs": 1111}')
    _write_record(repo, "suitec", "current", "pass", 3420.0)
    result = _run_in(repo, ["--collection", "suitec", "--", sys.executable, "-c", "pass"], env=env)
    err = result.stderr.decode()
    assert "max-runtime ceiling 1111s;" in err and "derived from" not in err


def test_ceiling_kill_names_the_junit_fate_and_the_partial_log_kept(tmp_path, capsys):
    module = _load_wrapper_module()
    log = tmp_path / "run-1.log.tmp"
    log.write_bytes(
        b"[gw0] [ 97%] PASSED tests/a.py::ok\n"
        b"[gw1] [ 98%] FAILED tests/a.py::bad\n"
        b"ERROR tests/b.py::worse\n"
    )
    proc = mock.Mock()
    proc.wait.side_effect = subprocess.TimeoutExpired("x", 0.25)
    junit = tmp_path / "never.xml"
    with mock.patch.object(module, "_dump_process_tree", lambda p: None), \
         mock.patch.object(module, "_kill_process_tree", lambda p, *_: 1):
        assert module._wait_interruptible(
            proc, max_runtime=0.01, junit_path=str(junit), log_path=str(log)
        ) == module._MAX_RUNTIME_EXIT_CODE
    err = capsys.readouterr().err
    assert "No junit was written" in err and str(junit) in err
    assert "Partial output kept" in err and "current.log" in err
    assert "reached 98%" in err
    assert "2 failure line(s) already printed" in err
    assert "tests/a.py::bad" in err and "tests/b.py::worse" in err


def test_partial_report_without_a_log_or_failures_says_so(tmp_path):
    module = _load_wrapper_module()
    assert "No suite-run log was kept" in module._partial_report(None)
    log = tmp_path / "run.log.tmp"
    log.write_bytes(b"....\n")
    report = module._partial_report(str(log))
    assert "no percentage was printed" in report and "no failure lines were printed" in report


@pytest.mark.deliberate_wall_clock(
    reason="a child that ignores the ceiling is killed on a wall-clock deadline; the survival check is time"
)
def test_focused_slot_ceiling_kills_tree(tmp_path):
    psutil = pytest.importorskip("psutil")
    settings = tmp_path / "settings"
    settings.mkdir()
    env = _base_env(settings)
    _declare_ceiling(tmp_path, "{}")
    pids = tmp_path / "pids.txt"
    script = tmp_path / "ceiling_child.py"
    script.write_text(
        """import os, signal, subprocess, sys, time

def spawn(role):
    return subprocess.Popen(
        [sys.executable, __file__, sys.argv[1], role],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )

role = sys.argv[2]
for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
    if hasattr(signal, name):
        signal.signal(getattr(signal, name), signal.SIG_IGN)
with open(sys.argv[1], "a") as stream:
    print(role, os.getpid(), file=stream)
if role == "root":
    spawn("parent").wait()
elif role == "parent":
    spawn("orphan")
    sys.exit(0)
time.sleep(120)
""",
        encoding="utf-8",
    )
    with subprocess.Popen(
        [
            sys.executable, str(_WRAPPER), "--owner-label", "focused-slot",
            "--collection", "focused-slot", "--max-runtime", "5", "--",
            sys.executable, str(script), str(pids), "root",
        ],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as wrapper:
        try:
            _, stderr = wrapper.communicate(timeout=30)
        finally:
            if wrapper.poll() is None:
                wrapper.kill()
            seen = dict(line.split() for line in (
                pids.read_text(encoding="utf-8").splitlines() if pids.exists() else []
            ))
            alive = {}
            for role, pid in seen.items():
                try:
                    child = psutil.Process(int(pid))
                    if child.status() != psutil.STATUS_ZOMBIE:
                        alive[role] = pid
                        if str(script) in child.cmdline():
                            child.kill()
                except psutil.NoSuchProcess:
                    continue
    assert wrapper.returncode == 124, stderr
    assert seen.keys() == {"root", "parent", "orphan"}, seen
    assert not alive, f"owned tree survived the ceiling: {alive}"
    assert not _lock_dir(settings, tmp_path).exists()
    wait = _run(["--wait", "--wait-timeout", "5"], env=env, timeout=10)
    assert wait.returncode == 0, wait.stderr

    record_dir = tmp_path / ".coordinator-local" / "suite-runs" / "focused-slot"
    outcomes = list(record_dir.glob("timeout-*.json"))
    assert len(outcomes) == 1, outcomes
    record = json.loads(outcomes[0].read_text(encoding="utf-8"))
    assert record["outcome"] == "timeout"
    if sys.platform == "win32":
        assert "Windows Job Object is empty" in stderr
    assert record["slot"] == str(_lock_dir(settings, tmp_path))
    assert "focused-slot" in record["slot_owner"]
    assert record["wrapper_pid"] == wrapper.pid
    current = json.loads((record_dir / "current.json").read_text(encoding="utf-8"))
    assert current["log_truncated"] is False


def test_resource_class_flag_is_repeatable_and_validated(tmp_path):
    module = _load_wrapper_module()
    parsed = module._parse_args(["--resource-class", "editor", "--resource-class=gpu", "--", "x"])
    assert parsed[5] == ["editor", "gpu"]
    assert module._parse_args(["--", "x"])[5] == []
    bad = _run(["--resource-class", "bogus", "--", sys.executable, "-c", "pass"], env=_base_env(tmp_path))
    assert bad.returncode == 2
    assert "--resource-class" in bad.stderr
    missing = _run(["--resource-class"], env=_base_env(tmp_path))
    assert missing.returncode == 2


def _worktree(root: Path, name: str) -> Path:
    path = root / name
    (path / ".git").mkdir(parents=True)
    return path


def _stamp_fresh_box(job_types) -> None:
    """A fresh capacity sample plus a measured peak per job type, so admission is measured, not unmeasured."""
    from coordinator_core.group_em import capacity_record, job_peaks

    assert capacity_record.stamp(
        {
            "cores_logical": 16, "cores_physical": 8, "load_pct": 10.0,
            "ram_total_mb": 65536.0, "ram_avail_mb": 40000.0, "gpus": [],
        }
    )
    for job_type in job_types:
        assert job_peaks.record(job_type, {"ram_mb": 100.0})


def _hold_resources(resources, job_type):
    from coordinator_core.testing import suite_admission

    return suite_admission.held(
        "peer-holder", "UnrealEditor-Cmd.exe Proj.uproject", resources=resources,
        job_type=job_type, pid=os.getpid(), timeout=5.0, declared={"ram_mb": 1.0},
    )


def _reuse_fresh_in_process(tmp_path, monkeypatch, cwd: Path, flags, tail=()):
    """Run main() in ``cwd`` with --reuse-fresh and the tier-U gate waved through; returns the exit code."""
    from coordinator_core.session.tier_u_gate import TierUGateResult

    module = _load_wrapper_module()
    monkeypatch.setattr(
        module, "enforce_tier_u_gate", lambda *a, **k: TierUGateResult(proceed=True)
    )
    argv = ["--reuse-fresh", *flags, "--", sys.executable, "-c", "pass", *tail]
    return _in_process_main(module, monkeypatch, cwd, argv)


def test_editor_free_run_is_admitted_while_an_editor_class_holder_holds_another_worktree(
    tmp_path, monkeypatch
):
    from coordinator_core.testing import suite_admission as sa

    home = tmp_path / "home"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    editor_tree = _worktree(tmp_path, "editor-tree")
    (tmp_path / "free").mkdir()
    free_tree = _make_repo(tmp_path / "free")
    holder_resources = (*sa.resource_key(editor_tree), *sa.class_resources(["UnrealEditor-Cmd.exe"]))
    assert holder_resources[-1] == "class:editor"
    _stamp_fresh_box([sa.job_type(sa.resource_key(free_tree), "c")])
    with _hold_resources(holder_resources, sa.job_type(sa.resource_key(editor_tree), "c")) as got:
        assert got.admitted
        result = _run_in(
            free_tree, ["--collection", "c", "--", sys.executable, "-c", "print('ran')"],
            env=_base_env(home), timeout=60,
        )
    assert result.returncode == 0, result.stderr
    assert b"ran" in result.stdout
    assert b"[REFUSED]" not in result.stderr


@pytest.mark.parametrize(
    "flags, tail",
    [(["--resource-class", "editor"], ()), ([], ("UnrealEditor-Cmd.exe",))],
    ids=["declared", "inferred-from-argv"],
)
def test_second_editor_class_run_anywhere_is_refused_while_the_first_holds(
    tmp_path, monkeypatch, capfd, flags, tail
):
    from coordinator_core.testing import suite_admission as sa

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    editor_tree = _worktree(tmp_path, "editor-tree")
    other_tree = _worktree(tmp_path, "other-tree")
    _stamp_fresh_box([sa.job_type(sa.resource_key(editor_tree), "c")])
    resources = (*sa.resource_key(editor_tree), "class:editor")
    with _hold_resources(resources, sa.job_type(sa.resource_key(editor_tree), "c")) as got:
        assert got.admitted
        code = _reuse_fresh_in_process(tmp_path, monkeypatch, other_tree, flags, tail)
    assert code == 75
    assert "--wait" in capfd.readouterr().err


def test_same_worktree_run_is_refused_while_the_holder_holds_it(tmp_path, monkeypatch, capfd):
    from coordinator_core.testing import suite_admission as sa

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    tree = _worktree(tmp_path, "tree")
    _stamp_fresh_box([sa.job_type(sa.resource_key(tree), "c")])
    with _hold_resources(sa.resource_key(tree), sa.job_type(sa.resource_key(tree), "c")) as got:
        assert got.admitted
        code = _reuse_fresh_in_process(tmp_path, monkeypatch, tree, [])
    assert code == 75
    assert "--wait" in capfd.readouterr().err


def test_editor_free_run_in_another_worktree_passes_the_reuse_fresh_precheck(tmp_path, monkeypatch):
    from coordinator_core.testing import suite_admission as sa

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    editor_tree = _worktree(tmp_path, "editor-tree")
    other_tree = _worktree(tmp_path, "other-tree")
    _stamp_fresh_box([
        sa.job_type(sa.resource_key(editor_tree), "c"), sa.job_type(sa.resource_key(other_tree), "c"),
    ])
    with _hold_resources(
        (*sa.resource_key(editor_tree), "class:editor"), sa.job_type(sa.resource_key(editor_tree), "c")
    ) as got:
        assert got.admitted
        assert sa.holder_for(sa.resource_key(other_tree)) is None
        assert _reuse_fresh_in_process(tmp_path, monkeypatch, other_tree, ["--collection", "c"]) == 0


def test_a_live_legacy_lock_still_blocks_a_wrapper_run(tmp_path, monkeypatch, capfd):
    from coordinator_core.testing import suite_mutex

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    tree = _worktree(tmp_path, "tree")
    assert suite_mutex.acquire("legacy-peer", "validate-fast", pid=os.getpid())
    try:
        code = _reuse_fresh_in_process(tmp_path, monkeypatch, tree, [])
    finally:
        suite_mutex.release("legacy-peer")
    assert code == 75
    assert "--wait" in capfd.readouterr().err


def test_wrapper_takes_the_worktree_resource_lock_not_the_legacy_lock(tmp_path):
    env = _base_env(tmp_path)
    seen = tmp_path / "seen.json"
    script = (
        "import json, pathlib, sys\n"
        "pathlib.Path(sys.argv[3]).write_text(json.dumps({\n"
        "    'resource': pathlib.Path(sys.argv[1]).is_dir(), 'legacy': pathlib.Path(sys.argv[2]).exists()}))\n"
    )
    result = _run(
        ["--", sys.executable, "-c", script, str(_lock_dir(tmp_path)), str(_legacy_lock_dir(tmp_path)), str(seen)],
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(seen.read_text()) == {"resource": True, "legacy": False}


_THREE_TESTS = "def test_a():\n    pass\n\nasync def test_b():\n    pass\n\ndef test_c():\n    pass\n\ndef helper():\n    pass\n"


def test_named_files_test_count_reads_defs_nodeids_and_ignores_the_rest(tmp_path):
    module = _load_wrapper_module()
    (tmp_path / "t_three.py").write_text(_THREE_TESTS)
    (tmp_path / "t_none.py").write_text("def helper():\n    pass\n")
    (tmp_path / "pkg").mkdir()
    count = module._named_files_test_count
    assert count(["python", "t_three.py"], str(tmp_path)) == 3
    assert count(["python", "-m", "pytest", str(tmp_path / "t_three.py")], str(tmp_path)) == 3
    assert count(["pytest", "t_three.py::test_a"], str(tmp_path)) == 1
    assert count(["pytest", "t_three.py", "t_three.py::test_c"], str(tmp_path)) == 4
    assert count(["pytest"], str(tmp_path)) is None
    assert count(["pytest", "pkg"], str(tmp_path)) is None
    assert count(["pytest", "missing.py"], str(tmp_path)) is None
    assert count(["python", "t_none.py"], str(tmp_path)) is None


def test_named_files_state_a_derived_ceiling_and_skip_the_record(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    (repo / "t_three.py").write_text(_THREE_TESTS)
    _write_record(repo, "named", "current", "pass", 3420.0)
    result = _run_in(repo, ["--collection", "named", "--", sys.executable, "t_three.py"], env=env)
    err = result.stderr.decode()
    assert result.returncode == 0, err
    assert "max-runtime ceiling 900s (derived from 3 tests in the named files)" in err
    assert "last recorded" not in err


def test_explicit_max_runtime_and_repo_declaration_still_beat_named_files(tmp_path):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    (repo / "t_three.py").write_text(_THREE_TESTS)
    explicit = _run_in(
        repo, ["--collection", "n1", "--max-runtime", "123", "--", sys.executable, "t_three.py"], env=env)
    err = explicit.stderr.decode()
    assert "max-runtime ceiling 123s;" in err and "derived from" not in err
    _declare_ceiling(repo, '{"max_runtime_secs": 1111}')
    declared = _run_in(repo, ["--collection", "n2", "--", sys.executable, "t_three.py"], env=env)
    err = declared.stderr.decode()
    assert "max-runtime ceiling 1111s;" in err and "derived from" not in err


@pytest.mark.parametrize("code,outcome", [(0, "pass"), (3, "fail")])
def test_every_spawned_run_ends_with_a_receipt_line(tmp_path, code, outcome):
    repo = _make_repo(tmp_path)
    env = _base_env(tmp_path / "home")
    result = _run_in(
        repo, ["--collection", "rc", "--", sys.executable, "-c", f"import sys; print('out'); sys.exit({code})"],
        env=env)
    lines = result.stderr.decode().strip().splitlines()
    assert result.returncode == code
    assert lines[-1].startswith("suite-run: receipt collection=rc ")
    assert f"outcome={outcome} exit={code} wall=" in lines[-1]
    assert "s log=" in lines[-1] and not lines[-1].endswith("log=-")


def test_receipt_is_printed_outside_a_git_repo_and_after_the_reuse_ran_line(tmp_path):
    env = _base_env(tmp_path / "home")
    outside = _run(["--collection", "rc2", "--", sys.executable, "-c", "pass"], env=env)
    last = outside.stderr.strip().splitlines()[-1]
    assert last.startswith("suite-run: receipt collection=rc2 outcome=pass exit=0 wall=") and last.endswith("log=-")
    repo, cmd, _counter = _counter_setup(tmp_path)
    reuse = _run_in(repo, _reuse_args(cmd, "rc3"), env=env)
    assert reuse.returncode == 0, reuse.stderr
    lines = reuse.stderr.decode().strip().splitlines()
    ran = [i for i, line in enumerate(lines) if line.startswith("suite-run: ran rc3@")]
    assert ran and ran[0] < len(lines) - 1
    assert lines[-1].startswith("suite-run: receipt collection=rc3 outcome=pass")


def _scoped_argv(*tail):
    return [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", *tail]


def test_is_scoped_requires_pytest_naming_only_existing_py_files(tmp_path):
    module = _load_wrapper_module()
    (tmp_path / "test_a.py").write_text("def test_a():\n    pass\n")
    (tmp_path / "pkg").mkdir()
    cwd = str(tmp_path)
    py = sys.executable
    assert module._is_scoped([py, "-m", "pytest", "test_a.py"], cwd)
    assert module._is_scoped(["pytest", "test_a.py::test_a", "-x"], cwd)
    assert module._is_scoped(["pytest", "-k", "pkg", "-m", "slow", "test_a.py"], cwd)
    assert module._is_scoped(["pytest", "-p", "no:cacheprovider", "--rootdir", "pkg", "test_a.py"], cwd)
    assert not module._is_scoped(["pytest"], cwd)
    assert not module._is_scoped(["pytest", "pkg"], cwd)
    assert not module._is_scoped(["pytest", "test_a.py", "pkg"], cwd)
    assert not module._is_scoped(["pytest", "missing.py"], cwd)
    assert not module._is_scoped(["pytest", "-k", "test_a.py"], cwd)
    assert not module._is_scoped([py, "test_a.py"], cwd)
    assert not module._is_scoped([py, "-c", "pass"], cwd)
    assert not module._is_scoped([], cwd)


@pytest.fixture
def _foreign_subject():
    proc = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    try:
        yield proc.pid
    finally:
        proc.kill()
        proc.wait()


def _scoped_tree(tmp_path: Path) -> Path:
    tree = _worktree(tmp_path, "tree")
    (tree / "test_ok.py").write_text("def test_ok():\n    pass\n")
    return tree


def test_two_scoped_wrapper_runs_in_one_worktree_are_both_admitted(
    tmp_path, monkeypatch, capfd, _foreign_subject
):
    from coordinator_core.testing import suite_admission as sa

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sa, "scoped_slot_count", lambda: 2)
    tree = _scoped_tree(tmp_path)
    _stamp_fresh_box([sa.job_type(sa.resource_key(tree), "c")])
    with sa.held(
        "peer-holder", "pytest test_ok.py", resources=sa.resource_key(tree),
        job_type=sa.job_type(sa.resource_key(tree), "c"), pid=_foreign_subject, timeout=5.0,
        declared={"ram_mb": 1.0}, scoped=True,
    ) as peer:
        assert peer.admitted and peer.slot == 0
        capfd.readouterr()
        code = _reuse_fresh_in_process_with(
            tmp_path, monkeypatch, tree, ["--collection", "c"], _scoped_argv("test_ok.py")
        )
    assert code == 0
    assert "suite-admission: scoped slot 1/2" in capfd.readouterr().err


def test_a_broad_run_is_refused_while_a_scoped_run_holds_a_slot(
    tmp_path, monkeypatch, capfd, _foreign_subject
):
    from coordinator_core.testing import suite_admission as sa

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sa, "scoped_slot_count", lambda: 2)
    tree = _scoped_tree(tmp_path)
    _stamp_fresh_box([sa.job_type(sa.resource_key(tree), "c")])
    with sa.held(
        "peer-holder", "pytest test_ok.py", resources=sa.resource_key(tree),
        job_type=sa.job_type(sa.resource_key(tree), "c"), pid=_foreign_subject, timeout=5.0,
        declared={"ram_mb": 1.0}, scoped=True,
    ) as peer:
        assert peer.admitted
        code = _reuse_fresh_in_process_with(
            tmp_path, monkeypatch, tree, ["--collection", "c"], [sys.executable, "-c", "pass"]
        )
    assert code == 75
    assert "--wait" in capfd.readouterr().err


def test_a_scoped_run_is_refused_while_a_broad_run_holds_the_worktree(tmp_path, monkeypatch, capfd):
    from coordinator_core.testing import suite_admission as sa

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sa, "scoped_slot_count", lambda: 2)
    tree = _scoped_tree(tmp_path)
    _stamp_fresh_box([sa.job_type(sa.resource_key(tree), "c")])
    with _hold_resources(sa.resource_key(tree), sa.job_type(sa.resource_key(tree), "c")) as got:
        assert got.admitted
        code = _reuse_fresh_in_process_with(
            tmp_path, monkeypatch, tree, ["--collection", "c"], _scoped_argv("test_ok.py")
        )
    assert code == 75
    assert "--wait" in capfd.readouterr().err


def test_a_broad_wrapper_run_reports_exclusive_admission(tmp_path, monkeypatch, capfd):
    from coordinator_core.testing import suite_admission as sa

    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    tree = _scoped_tree(tmp_path)
    _stamp_fresh_box([sa.job_type(sa.resource_key(tree), "c")])
    code = _reuse_fresh_in_process_with(
        tmp_path, monkeypatch, tree, ["--collection", "c"], [sys.executable, "-c", "pass"]
    )
    assert code == 0
    assert "suite-admission: exclusive" in capfd.readouterr().err


def _reuse_fresh_in_process_with(tmp_path, monkeypatch, cwd: Path, flags, command):
    """Run main() in ``cwd`` with --reuse-fresh, the tier-U gate waved through and an explicit child command."""
    from coordinator_core.session.tier_u_gate import TierUGateResult

    module = _load_wrapper_module()
    monkeypatch.setattr(
        module, "enforce_tier_u_gate", lambda *a, **k: TierUGateResult(proceed=True)
    )
    return _in_process_main(module, monkeypatch, cwd, ["--reuse-fresh", *flags, "--", *command])


_PRIORITY_PROBE = """import os, sys, time; time.sleep(0.5); print("nice", os.getpriority(os.PRIO_PROCESS, 0) if sys.platform != "win32" else __import__("psutil").Process().nice() == __import__("psutil").BELOW_NORMAL_PRIORITY_CLASS)"""


def test_the_wrapped_run_is_below_normal_priority(tmp_path):
    result = _run(["--", sys.executable, "-c", _PRIORITY_PROBE], env=_base_env(tmp_path))
    assert result.returncode == 0, result.stderr
    assert ("nice True" if sys.platform == "win32" else "nice 10") in result.stdout
