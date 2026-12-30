"""Run a plan's recorded prime-exit-criterion falsifier and report what it observed.

Indeterminate (unparseable, unanchored, timed out, unlaunchable) is never a pass:
`passed` is None and `ran` is False.
"""
from __future__ import annotations

import os
import re
import shlex
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from coordinator_core.execute_plan_assemble.falsifier_shape import falsifier_how_unanchored
from coordinator_core.win_portability import no_console_creationflags

_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_OUTPUT_CAP = 4000


@dataclass(frozen=True)
class FalsifierObservation:
    """`ran` is True only when the command exited by itself; `passed` is
    `exit_code == 0` then, else None (indeterminate)."""

    ran: bool
    exit_code: Optional[int]
    output: str
    passed: Optional[bool]


def _indeterminate(note: str) -> FalsifierObservation:
    return FalsifierObservation(ran=False, exit_code=None, output=note, passed=None)


def command_argv(how: str) -> Optional[list]:
    """The backticked command of `how` split into arguments, or None. On Windows a backslash is a path separator."""
    match = _BACKTICK_RE.search(how)
    if match is None:
        return None
    lexer = shlex.shlex(match.group(1), posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    if os.name == "nt":
        lexer.escape = ""
    try:
        return list(lexer) or None
    except ValueError:
        return None


def _argv(how: str, root: Optional[Path] = None) -> Optional[list]:
    """A foreign `root`'s `python -m pytest` runs under its pinned interpreter; an unresolved pin raises `InterpreterPinDefect`."""
    argv = command_argv(how)
    if argv is None:
        return None
    if argv[0] in ("python", "python3"):
        argv[0] = sys.executable
        if root is not None and argv[1:3] == ["-m", "pytest"]:
            from coordinator_core.ops.dispatch_emit.interpreter_pin import is_foreign

            if is_foreign(root):
                from coordinator_core.pyresolve import pytest_python

                argv[0] = pytest_python(root)
    return argv


def run_recorded_falsifier(how: str, *, repo_root: Path, timeout_s: float) -> FalsifierObservation:
    """Run the backticked command in `how` (no shell, cwd=repo_root). Never raises."""
    if not isinstance(how, str):
        return _indeterminate("falsifier how is not a string")
    if falsifier_how_unanchored(how) is not None:
        return _indeterminate("falsifier how decides on an unanchored substring")
    from coordinator_core.ops.dispatch_emit.interpreter_pin import InterpreterPinDefect

    try:
        argv = _argv(how, repo_root)
    except InterpreterPinDefect as exc:
        return _indeterminate(str(exc))
    if argv is None:
        return _indeterminate("no parseable backticked command in falsifier how")
    # Trap: this one spawn is the plan's own observation, not engine work, so it
    # is not held to the engine spawn budget. The child runs an arbitrary plan
    # command (pytest spawns git and interpreters), so it is not a leaf:
    # no_console_creationflags, never leaf_spawn_creationflags (DETACHED_PROCESS
    # would pop a console per grandchild).
    # Trap: output goes to a file, never a pipe. After a timeout a pipe read waits for every
    # grandchild that holds it, which outlives the bound.
    try:
        with tempfile.TemporaryFile() as sink:
            proc = subprocess.run(
                argv,
                cwd=str(repo_root),
                stdout=sink,
                stderr=subprocess.STDOUT,
                timeout=timeout_s,
                shell=False,
                **no_console_creationflags(),
            )
            sink.seek(max(0, sink.seek(0, os.SEEK_END) - 4 * _OUTPUT_CAP))
            output = sink.read().decode("utf-8", errors="replace").replace("\r\n", "\n")[-_OUTPUT_CAP:]
    except subprocess.TimeoutExpired:
        return _indeterminate("falsifier timed out")
    except (OSError, ValueError) as exc:
        return _indeterminate(f"falsifier could not launch: {exc}")
    return FalsifierObservation(
        ran=True, exit_code=proc.returncode, output=output, passed=proc.returncode == 0
    )
