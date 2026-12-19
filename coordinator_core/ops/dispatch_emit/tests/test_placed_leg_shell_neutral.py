"""The leg-placement pre-check the default emit path renders into an executor brief is one shell-neutral naked-Python command: it parses under `bash -n`, carries no PowerShell-only token, and names a module that resolves and parses its flags."""
from __future__ import annotations

import importlib.util
import re
import shlex
import shutil
import subprocess

import pytest

from coordinator_core.ops import agent_leg_remote
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_placed_leg_argv_parses import (
    _CASES,
    _MODULE,
    _command,
    _compose,
    _prefix,
    decode_token,
)
from coordinator_core.win_portability import no_console_creationflags

_POWERSHELL_ONLY = (
    "$env:", "Set-Location", "Get-", "Start-Process", "Invoke-", "Write-Host", "-Command", "-EncodedCommand",
    "`", "$(", "| ForEach", "%{",
)
_PLACED_CASES = ["plain", "windows_brief_path", "forty_writes", "review_with_schema"]


@pytest.fixture(scope="module")
def staged_script() -> str:
    return _compose(residual=True)


def _rendered(staged_script: str, case: str) -> tuple[str, str, dict]:
    leg, extra, row = _CASES[case]
    command = _command(_prefix(staged_script, leg, extra, row))
    assert command is not None, "the default emit path rendered no placement command"
    return command, leg, row


def test_the_named_module_is_the_naked_python_entry_the_clause_calls():
    assert ask_compose.AGENT_LEG_REMOTE_MODULE == _MODULE
    assert importlib.util.find_spec(_MODULE) is not None


@pytest.mark.parametrize("case", _PLACED_CASES)
def test_the_rendered_command_is_one_python_module_call_with_no_powershell_only_token(staged_script, case):
    command, _leg, _row = _rendered(staged_script, case)
    assert re.fullmatch(rf"python -m {re.escape(_MODULE)} --argv [A-Za-z0-9_-]+", command), command[:200]
    assert not [tok for tok in _POWERSHELL_ONLY if tok in command], command[:200]
    assert "$" not in command and "|" not in command and "\n" not in command


@pytest.mark.parametrize("case", _PLACED_CASES)
def test_the_rendered_command_parses_under_bash_n(staged_script, case):
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("no bash on PATH")
    command, _leg, _row = _rendered(staged_script, case)
    result = subprocess.run(
        [bash, "-n", "-c", command], capture_output=True, text=True, timeout=30, **no_console_creationflags()
    )
    assert result.returncode == 0, result.stderr
    assert shlex.split(command, posix=True)[:3] == ["python", "-m", _MODULE]


@pytest.mark.parametrize("case", _PLACED_CASES)
def test_the_named_module_parses_the_flags_the_command_carries(staged_script, case):
    command, leg, row = _rendered(staged_script, case)
    args = agent_leg_remote._parser().parse_args(decode_token(command.rsplit(" ", 1)[1]))
    assert args.leg == leg and args.prompt_file == row["brief_path"] and args.out


def test_a_powershell_form_command_is_refused_by_the_token_check():
    ps_form = "Set-Location $env:REPO; python -m coordinator_core.ops.agent_leg_remote --argv abc"
    assert [tok for tok in _POWERSHELL_ONLY if tok in ps_form]
    assert not re.fullmatch(rf"python -m {re.escape(_MODULE)} --argv [A-Za-z0-9_-]+", ps_form)
