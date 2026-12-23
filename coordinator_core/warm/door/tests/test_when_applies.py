"""The door's `--when-applies=<legs> -- <command>` mode, run against a freshly built door.

No engine root and no listener exist: the mode must answer from the payload alone. A skipped payload
starts neither the command nor PYTHON_BIN (both are recorders that write a marker file); every doubtful
payload starts the command with the stdin bytes unchanged.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.warm.tests.door_test_support import DOOR_EXE
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.warm_tier]

_DOOR_DIR = Path(__file__).resolve().parents[1]
_LEGS = "guard-runaway-spawn,guard-family-stage-prompt-preamble"
_RECORDER = (
    "import os, sys\n"
    "data = sys.stdin.buffer.read()\n"
    "open(os.environ['WA_MARKER'], 'ab').write(data)\n"
    "sys.stdout.write('started-out')\n"
    "sys.stderr.write('started-err')\n"
    "sys.exit(int(os.environ.get('WA_EXIT', '0')))\n"
)


def _bash(command: str) -> bytes:
    return json.dumps(
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}}
    ).encode()


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Returns (door, python_bin_recorder_marker_path)."""
    if os.name == "nt":
        if not DOOR_EXE.exists():
            pytest.skip(f"no built door at {DOOR_EXE}")
        return DOOR_EXE, None
    compiler = next((shutil.which(c) for c in ("cc", "clang", "gcc") if shutil.which(c)), None)
    if compiler is None:
        pytest.skip("no C compiler")
    base = tmp_path_factory.mktemp("when-applies-door")
    pybin_marker = base / "pybin-marker"
    pybin = base / "pybin-recorder"
    pybin.write_text(f"#!/bin/sh\necho started >> '{pybin_marker}'\n")
    pybin.chmod(pybin.stat().st_mode | stat.S_IXUSR)
    out = base / "coordinator-invoke"
    subprocess.run(
        [compiler, "-O2", "-std=c11", f'-DPYTHON_BIN="{pybin}"', "-o", str(out),
         str(_DOOR_DIR / "door_posix.c"), str(_DOOR_DIR / "door_core.c")],
        check=True, capture_output=True, **no_console_creationflags(),
    )
    return out, pybin_marker


@pytest.fixture
def run(built, tmp_path):
    door, pybin_marker = built
    script = tmp_path / "recorder.py"
    script.write_text(_RECORDER)
    marker = tmp_path / "marker"
    empty_root = tmp_path / "no-engine"
    empty_root.mkdir()
    if pybin_marker is not None and pybin_marker.exists():
        pybin_marker.unlink()

    def go(payload: bytes, legs: str = _LEGS, exit_code: int = 0, argv_tail=None):
        env = dict(os.environ)
        env.update(
            WA_MARKER=str(marker),
            WA_EXIT=str(exit_code),
            COORDINATOR_DOOR_ENGINE_ROOT=str(empty_root),
            COORDINATOR_WARM_RUNTIME_BASE=str(tmp_path / "rt"),
            COORDINATOR_SETTINGS_HOME=str(tmp_path / "settings-home"),
        )
        for name in ("COORDINATOR_AGENT_ROLE", "COORDINATOR_AGENT_WORKER", "GIT_DIR", "GIT_COMMON_DIR"):
            env.pop(name, None)
        argv = [str(door), "--stdin-hook", f"--when-applies={legs}", "--"]
        argv += argv_tail if argv_tail is not None else [sys.executable, str(script)]
        proc = subprocess.run(
            argv, input=payload, capture_output=True, env=env, timeout=60, **no_console_creationflags()
        )
        started = marker.read_bytes() if marker.exists() else None
        if marker.exists():
            marker.unlink()
        py_started = pybin_marker is not None and pybin_marker.exists()
        return proc, started, py_started

    return go


def test_skipped_payload_starts_nothing(run, tmp_path):
    proc, started, py_started = run(_bash("ls -la"))
    assert not (tmp_path / "rt").exists() and not (tmp_path / "settings-home").exists()
    assert proc.returncode == 0
    assert proc.stdout == b"" and proc.stderr == b""
    assert started is None
    assert not py_started


@pytest.mark.parametrize("command", ["python3 x.py", "codex exec topic"])
def test_applicable_payload_starts_command_with_stdin_intact(run, command):
    payload = _bash(command)
    proc, started, _ = run(payload)
    assert started == payload
    assert proc.stdout == b"started-out" and proc.stderr == b"started-err"
    assert proc.returncode == 0


@pytest.mark.parametrize(
    "payload",
    [b"", b"{", b"[]", b'{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"ls'],
    ids=["empty", "truncated", "non-object", "cut-mid-string"],
)
def test_doubtful_payload_starts_command(run, payload):
    proc, started, _ = run(payload)
    assert started == payload or (payload == b"" and started == b"")
    assert proc.returncode == 0


def test_unknown_leg_starts_command(run):
    payload = _bash("ls")
    _, started, _ = run(payload, legs="guard-runaway-spawn,no-such-leg")
    assert started == payload


def test_payload_over_limit_reaches_command_whole(run):
    payload = _bash("ls " + "a" * (1024 * 1024 + 4096))
    proc, started, _ = run(payload)
    assert len(payload) > 1024 * 1024
    assert started == payload
    assert proc.returncode == 0


@pytest.mark.parametrize("code", [0, 2])
def test_exit_code_passes_through(run, code):
    proc, started, _ = run(_bash("python3 x.py"), exit_code=code)
    assert started is not None
    assert proc.returncode == code
    assert proc.stdout == b"started-out" and proc.stderr == b"started-err"


def test_command_that_cannot_start_passes_loudly_exit_0(run):
    proc, started, _ = run(_bash("python3 x.py"), argv_tail=["no-such-command-for-door-test"])
    assert proc.returncode == 0
    assert started is None


def test_missing_command_is_exit_1_not_2(built, tmp_path):
    door, _ = built
    for tail in ([], ["--"]):
        proc = subprocess.run(
            [str(door), f"--when-applies={_LEGS}", *tail], input=b"", capture_output=True,
            timeout=60, **no_console_creationflags(),
        )
        assert proc.returncode == 1
        assert proc.stderr.strip() != b""
        assert proc.stdout == b""
