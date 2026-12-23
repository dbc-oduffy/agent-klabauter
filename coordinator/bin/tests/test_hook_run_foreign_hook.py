"""hook-run's `hooks.foreign_hook` form: it always starts the command itself, with its own environment."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

_HOOK_RUN = Path(__file__).resolve().parents[1] / "hook-run.py"
_EVENT = b'{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"echo \xc4\x8d"}}'
_GUARD = (
    "import os, sys\n"
    "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
    "sys.stderr.write(os.environ.get('CALLER_ONLY', '') + ' ' + ' '.join(sys.argv[1:]))\n"
    "sys.exit(2)\n"
)


@pytest.fixture
def script(tmp_path):
    path = tmp_path / "guard.py"
    path.write_text(_GUARD, encoding="utf-8")
    return str(path)


def _run(*words):
    return subprocess.run(
        [sys.executable, str(_HOOK_RUN), "--stdin-hook", "hooks.foreign_hook", *words],
        input=_EVENT,
        capture_output=True,
        env={**os.environ, "CALLER_ONLY": "mine"},
        timeout=60,
        **no_console_creationflags(),
    )


def test_one_path_form_passes_exit_two_and_both_streams_through(script):
    done = _run(script)
    assert (done.returncode, done.stdout, done.stderr) == (2, _EVENT, b"mine ")


def test_interpreter_form_passes_the_arguments(script):
    done = _run("--", sys.executable, script, "one", "two")
    assert (done.returncode, done.stderr) == (2, b"mine one two")


def test_a_missing_script_ends_as_the_interpreter_ends_it(tmp_path):
    done = _run(str(tmp_path / "gone.py"))
    assert done.returncode == 2 and b"gone.py" in done.stderr


def test_interpreter_options_and_the_hooks_own_advisory_argument_pass_through(script):
    done = _run("--", sys.executable, "-u", script, "--advisory")
    assert (done.returncode, done.stderr) == (2, b"mine --advisory")


@pytest.mark.skipif(os.name != "nt", reason="a Windows program lookup")
@pytest.mark.parametrize("as_path", [False, True])
def test_a_program_with_a_dot_in_its_name_is_found(tmp_path, monkeypatch, as_path):
    tools = tmp_path / "tools"
    tools.mkdir()
    shutil.copy2(os.environ["COMSPEC"], tools / "guard3.11.exe")
    monkeypatch.setenv("PATH", str(tools) + os.pathsep + os.environ["PATH"])
    named = str(tools / "guard3.11") if as_path else "guard3.11"
    done = _run("--", named, "/c", "exit", "2")
    assert done.returncode == 2, done.stderr


@pytest.mark.skipif(os.name != "nt", reason="a Windows program lookup")
def test_an_earlier_command_file_does_not_beat_a_later_program(script, tmp_path, monkeypatch):
    early = tmp_path / "early"
    early.mkdir()
    (early / "python.cmd").write_bytes(b"@exit /b 7\r\n")
    later = os.path.dirname(sys.executable)
    monkeypatch.setenv("PATH", os.pathsep.join([str(early), later, os.environ["PATH"]]))
    done = _run("--", "python", script)
    assert done.returncode == 2, done.stderr


def test_a_program_that_cannot_be_found_says_so(script):
    done = _run("--", "nothing3.11", script)
    assert done.returncode == 127 and b"nothing3.11" in done.stderr
