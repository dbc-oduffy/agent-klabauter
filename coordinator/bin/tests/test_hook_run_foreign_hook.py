"""hook-run's `hooks.foreign_hook` form: it always starts the command itself, with its own environment."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process]

_HOOK_RUN = Path(__file__).resolve().parents[1] / "hook-run.py"
_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[3] / "coordinator_core/warm/door/tests/guard_merge_vectors.json"
    ).read_text(encoding="utf-8")
)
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


def _run(*words, event=_EVENT):
    return subprocess.run(
        [sys.executable, str(_HOOK_RUN), "--stdin-hook", "hooks.foreign_hook", *words],
        input=event,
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


def _exact(part: dict, name: str) -> bytes:
    exact = part.get(name + "_b64")
    return base64.b64decode(exact) if exact is not None else part[name].encode("utf-8")


def _scripts(tmp_path, parts) -> "list[str]":
    paths = []
    for i, (code, out, err) in enumerate(parts):
        path = tmp_path / ("part%d.py" % i)
        path.write_text(
            "import sys\nsys.stdin.buffer.read()\n"
            "sys.stdout.buffer.write(%r)\nsys.stderr.buffer.write(%r)\nsys.exit(%d)\n" % (out, err, code),
            encoding="utf-8",
        )
        paths.append(str(path))
    return paths


def _merged(tmp_path, event: str, parts) -> "tuple[int, bytes, bytes]":
    words = _scripts(tmp_path, parts)
    if len(words) > 1:
        words.append("--repeatable")
    done = _run(*words, event=json.dumps({"hook_event_name": event}).encode("utf-8"))
    return done.returncode, done.stdout, done.stderr


@pytest.mark.parametrize("vector", _VECTORS, ids=[v["name"] for v in _VECTORS])
def test_the_merge_gives_the_shared_vectors_bytes(tmp_path, vector) -> None:
    parts = [(p["code"], _exact(p, "stdout"), _exact(p, "stderr")) for p in vector["parts"]]
    want = vector["expected"]
    assert _merged(tmp_path, vector["event"], parts) == (
        want["code"],
        _exact(want, "stdout"),
        _exact(want, "stderr"),
    )


def test_numbers_and_lone_surrogates_are_written_as_the_native_merge_writes_them(tmp_path) -> None:
    parts = [(0, b'{"n":[1.50,1E3,-0],"s":"\\ud800"}', b""), (0, b"", b"")]
    assert _merged(tmp_path, "PreToolUse", parts)[1] == (
        '{"n":[1.50,1E3,-0],"s":"%s"}\n' % ("\ufffd" * 3)
    ).encode("utf-8")


@pytest.mark.parametrize("depth, answer_read", [(200, True), (201, False)])
def test_an_answer_nested_too_deep_is_plain_text(tmp_path, depth, answer_read) -> None:
    said = b'{"decision":"block","x":' + b"[" * (depth - 1) + b"1" + b"]" * (depth - 1) + b"}"
    code, out, err = _merged(tmp_path, "PreToolUse", [(0, said, b""), (2, b"", b"no")])
    assert (code, out != b"") == ((0, True) if answer_read else (2, False)), err


def test_the_scripts_run_at_the_same_time(tmp_path) -> None:
    words = []
    for mine, other in (("a", "b"), ("b", "a")):
        path = tmp_path / (mine + ".py")
        path.write_text(
            "import pathlib, sys, time\n"
            "here = pathlib.Path(__file__).parent\n"
            "(here / %r).touch()\n"
            "end = time.time() + 30\n"
            "while not (here / %r).exists():\n"
            "    if time.time() > end:\n"
            "        sys.exit(3)\n"
            "    time.sleep(0.01)\n" % (mine + ".up", other + ".up"),
            encoding="utf-8",
        )
        words.append(str(path))
    done = _run(*words, "--repeatable")
    assert (done.returncode, done.stderr) == (0, b"")


@pytest.mark.parametrize(
    "lead, tail",
    [
        ((), ()),
        ((), ("--repeatable", "extra")),
        ((), ("extra", "--repeatable")),
        (("--advisory",), ("--repeatable",)),
    ],
)
def test_without_a_plain_repeatable_line_the_first_script_runs_alone(tmp_path, lead, tail) -> None:
    words = _scripts(tmp_path, [(0, b"one", b""), (2, b"two", b"no")])
    done = subprocess.run(
        [sys.executable, str(_HOOK_RUN), *lead, "hooks.foreign_hook", *words, *tail],
        input=_EVENT,
        capture_output=True,
        timeout=60,
        **no_console_creationflags(),
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, b"one", b"")


def test_one_script_gets_no_word(script) -> None:
    done = _run(script, "--repeatable")
    assert (done.returncode, done.stdout, done.stderr) == (2, _EVENT, b"mine ")


def test_several_scripts_each_get_the_event_and_the_environment_but_no_word(script, tmp_path) -> None:
    second = tmp_path / "second.py"
    second.write_text(_GUARD, encoding="utf-8")
    done = _run(script, str(second), "--repeatable")
    assert (done.returncode, done.stdout, done.stderr) == (2, b"", b"mine \n" + _EVENT + b"\nmine ")


_NO_START = (
    "import runpy, subprocess, sys\n"
    "class Popen(subprocess.Popen):\n"
    "    def __init__(self, args, *a, **k):\n"
    "        if str(args[-1]).endswith('cannot.py'):\n"
    "            raise OSError('no')\n"
    "        super().__init__(args, *a, **k)\n"
    "subprocess.Popen = Popen\n"
    "sys.argv = sys.argv[1:]\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n"
)


@pytest.mark.parametrize("sibling_code, want", [(2, 2), (0, 1)])
def test_a_script_that_cannot_start_does_not_drop_a_refusal(tmp_path, sibling_code, want) -> None:
    [sibling] = _scripts(tmp_path, [(sibling_code, b"", b"said")])
    cannot = str(tmp_path / "cannot.py")
    done = subprocess.run(
        [sys.executable, "-c", _NO_START, str(_HOOK_RUN), "hooks.foreign_hook", sibling, cannot,
         "--repeatable"],
        input=_EVENT,
        capture_output=True,
        timeout=60,
        **no_console_creationflags(),
    )
    assert done.returncode == want, done.stderr
    assert b"said" in done.stderr and b"cannot.py could not be started" in done.stderr


@pytest.mark.deliberate_wall_clock(reason="the sibling hangs; the refusal must come at the row's timeout")
def test_a_hanging_sibling_does_not_carry_a_refusal_past_the_row_timeout(tmp_path) -> None:
    [refuses] = _scripts(tmp_path, [(2, b"", b"refused")])
    hung = tmp_path / "hung.py"
    hung.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")
    began = time.monotonic()
    done = _run(str(hung), refuses, "--repeatable")
    assert time.monotonic() - began < 5.0
    assert done.returncode == 2 and b"refused" in done.stderr and b"hung.py was cut short" in done.stderr


def test_the_py_ending_is_matched_without_regard_to_case(tmp_path) -> None:
    allows, refuses = _scripts(tmp_path, [(0, b"", b""), (2, b"", b"refused")])
    upper = Path(allows).rename(tmp_path / "allows.PY")
    done = _run(str(upper), refuses, "--repeatable")
    assert done.returncode == 2, done.stderr
