"""`hook-run --stdin-hook --when-applies=<leg> -- <command>` always starts the command, engine-free."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

_HOOK_RUN = Path(__file__).resolve().parents[1] / "hook-run.py"


def _run(args, stdin="", env_extra=None):
    env = {**os.environ, "COORDINATOR_ENGINE_ROOT": os.path.join(os.devnull, "no-engine")}
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, str(_HOOK_RUN), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_starts_command_passes_streams_and_exit_code_with_unresolvable_engine():
    code = "import sys; d=sys.stdin.read(); print('out:'+d); sys.stderr.write('err'); sys.exit(7)"
    done = _run(
        ["--stdin-hook", "--when-applies=guard-a,guard-b", "--", sys.executable, "-c", code],
        stdin='{"tool_name":"Bash"}',
    )
    assert done.returncode == 7
    assert 'out:{"tool_name":"Bash"}' in done.stdout
    assert "err" in done.stderr


def test_starts_command_for_any_payload():
    done = _run(
        ["--when-applies=x", "--", sys.executable, "-c", "print('started')"],
        stdin='{"hook_event_name":"PreToolUse","tool_name":"Bash","tool_input":{"command":"ls"}}',
    )
    assert done.returncode == 0
    assert done.stdout.strip() == "started"


def test_conditions_file_leg_starts_command():
    done = _run(
        ["--when-applies=@" + os.path.join(os.devnull, "no-conditions"), "--", sys.executable, "-c", "print('started')"],
        stdin='{"tool_name":"Edit","cwd":"/nowhere"}',
    )
    assert done.returncode == 0
    assert done.stdout.strip() == "started"


def test_missing_separator_or_command_returns_1_not_2():
    for args in (["--when-applies=x"], ["--when-applies=x", "--"], ["--when-applies=x", sys.executable]):
        done = _run(args)
        assert done.returncode == 1
        assert done.stderr.count("\n") == 1
        assert done.stdout == ""


def test_unstartable_command_returns_1_with_one_stderr_line():
    done = _run(["--when-applies=x", "--", os.path.join(os.devnull, "not-a-command")])
    assert done.returncode == 1
    assert done.stderr.count("\n") == 1


def test_non_hooks_op_still_refused_with_2():
    assert _run(["not-hooks.x"]).returncode == 2
