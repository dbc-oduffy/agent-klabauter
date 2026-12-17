"""The placed agent-leg command the composed ask script emits is `python -m <module> --argv <token>`; cmd.exe, pwsh and bash deliver the token untouched and the decoded list parses."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops import agent_leg_remote
from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_placed_leg_argv_parses import (
    _CASES,
    _MODULE,
    _RUN_ID,
    _WRITES_40,
    _command,
    _compose,
    _prefix,
    decode_token,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the cmd.exe and pwsh round-trips are Windows-specific")

_REPO_ROOT = "D:/agent-klabauter"
_RUN_ABS = f"{_REPO_ROOT}/{ask_compose.RUN_DIR_ROOT}/{_RUN_ID}"
_TOKEN_COMMAND = re.compile(rf"^python -m {re.escape(_MODULE)} --argv ([A-Za-z0-9_-]+)$")
_ODD_ROW = {"id": "C1", "brief_path": "scratch/a%20b \u00e9 briefs/C1.md", "model": "sonnet", "writes": ["100%/\u00fc.py"]}
_PROBE = "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"
_CMD_LINE_LIMIT = 8191


@pytest.fixture(scope="module")
def staged_script() -> str:
    return _compose(residual=True)


def _expected(leg: str, extra: list[str], row: dict) -> list[str]:
    argv = [
        "--leg", leg, "--run-id", _RUN_ID, "--repo-root", _REPO_ROOT, "--out", f"{_RUN_ABS}/{leg}-{row['id']}.result.json",
        "--prompt-file", row["brief_path"],
    ]
    if row.get("model"):
        argv += ["--model", row["model"]]
    if leg == "executor":
        argv += ["--writes", *row.get("writes", [])]
    return argv + extra


_PLACED = {
    "executor": ("executor", [], _CASES["plain"][2]),
    "windows_brief_path": ("executor", [], _CASES["windows_brief_path"][2]),
    "forty_writes": ("executor", [], _CASES["forty_writes"][2]),
    "review": ("review", _CASES["review_with_schema"][1], _CASES["review_with_schema"][2]),
    "percent_and_non_ascii": ("executor", [], _ODD_ROW),
}


def _command_of(staged_script: str, case: str) -> str:
    leg, extra, row = _PLACED[case]
    command = _command(_prefix(staged_script, leg, extra, row))
    assert command is not None, "the prefix carries no command"
    return command


@pytest.mark.parametrize("case", list(_PLACED))
def test_the_placed_command_is_one_quote_free_line_carrying_the_exact_argv(staged_script, case):
    leg, extra, row = _PLACED[case]
    command = _command_of(staged_script, case)
    assert "\n" not in command and "'" not in command and '"' not in command
    match = _TOKEN_COMMAND.match(command)
    assert match, f"the command is not `python -m {_MODULE} --argv <token>`: {command[:200]}"
    assert decode_token(match.group(1)) == _expected(leg, extra, row)


def test_the_prompt_travels_as_a_path_and_the_forty_writes_command_fits_cmd_exe(staged_script):
    argv = decode_token(_TOKEN_COMMAND.match(_command_of(staged_script, "forty_writes")).group(1))
    assert argv[argv.index("--prompt-file") + 1] == "scratch/b.md"
    assert argv[argv.index("--writes") + 1 :] == _WRITES_40
    assert len(_command_of(staged_script, "forty_writes")) < _CMD_LINE_LIMIT


@pytest.fixture(scope="module")
def probe(tmp_path_factory) -> Path:
    path = tmp_path_factory.mktemp("leg_probe") / "argv_echo.py"
    path.write_text(_PROBE, encoding="utf-8")
    return path


def _swap_module(command: str, probe_path: Path) -> str:
    return command.replace(f"-m {_MODULE}", probe_path.as_posix(), 1)


def _env() -> dict[str, str]:
    return {**os.environ, "PATH": str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")}


def _echoed(argv_line: subprocess.CompletedProcess) -> list[str]:
    assert argv_line.returncode == 0, argv_line.stderr
    return json.loads(argv_line.stdout.strip().splitlines()[-1])


def _git_bash() -> str | None:
    found = shutil.which("bash")
    if found and "system32" not in found.lower().replace("\\", "/"):
        return found
    return None


def _shell_runner(shell: str, command: str):
    if shell == "cmd":
        return "cmd.exe /c " + command
    if shell == "pwsh":
        exe = shutil.which("pwsh")
        assert exe, "pwsh is not on PATH: the pwsh round-trip is part of the acceptance oracle"
        return [exe, "-NoProfile", "-NonInteractive", "-Command", command]
    exe = _git_bash()
    if exe is None:
        pytest.skip("no Git bash on PATH")
    return [exe, "-c", command]


@pytest.mark.parametrize("shell", ["cmd", "pwsh", "bash"])
@pytest.mark.parametrize("case", list(_PLACED))
def test_every_shell_delivers_the_single_token_unchanged_and_the_decoded_list_parses(staged_script, probe, shell, case):
    leg, extra, row = _PLACED[case]
    command = _command_of(staged_script, case)
    token = _TOKEN_COMMAND.match(command).group(1)
    runner = _shell_runner(shell, _swap_module(command, probe))
    result = subprocess.run(
        runner, capture_output=True, text=True, encoding="utf-8", timeout=60, env=_env(), **no_console_creationflags()
    )
    delivered = _echoed(result)
    assert delivered == ["--argv", token]
    args = agent_leg_remote._parser().parse_args(decode_token(delivered[1]))
    assert args.leg == leg and args.prompt_file == row["brief_path"] and args.out
    assert args.run_id == _RUN_ID and args.repo_root == _REPO_ROOT
