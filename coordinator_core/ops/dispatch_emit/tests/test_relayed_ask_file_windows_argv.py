"""The relayed --relayed-ask-file flag round-trips under Windows and POSIX argv rules for a Windows-shaped record root."""

from __future__ import annotations

import shlex
from unittest import mock

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import _relayed_ask_file_arg, compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import RELAYED_ASK_FILE
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

pytestmark = pytest.mark.complete

_DRIVE = "Z" + ":"
_WIN_ROOT = _DRIVE + "\\synthetic dir\\repo with space"
_RECORD = f"{_WIN_ROOT}\\state\\warp\\run-1"
_POSIX_ROOT = _WIN_ROOT.replace("\\", "/")
_EXPECTED = _POSIX_ROOT + "/state/warp/run-1/" + RELAYED_ASK_FILE


def _windows_argv(command_line: str) -> list[str]:
    """CommandLineToArgvW-style splitting: whitespace separates, double quotes group, single quotes are literal."""
    args: list[str] = []
    cur: list[str] = []
    in_quote = False
    started = False
    i, n = 0, len(command_line)
    while i < n:
        ch = command_line[i]
        if ch == "\\":
            j = i
            while j < n and command_line[j] == "\\":
                j += 1
            slashes = j - i
            if j < n and command_line[j] == '"':
                cur.append("\\" * (slashes // 2))
                if slashes % 2:
                    cur.append('"')
                    i = j + 1
                else:
                    i = j
                started = True
                continue
            cur.append("\\" * slashes)
            started = True
            i = j
            continue
        if ch == '"':
            in_quote = not in_quote
            started = True
        elif ch in " \t" and not in_quote:
            if started:
                args.append("".join(cur))
                cur, started = [], False
        else:
            cur.append(ch)
            started = True
        i += 1
    if started:
        args.append("".join(cur))
    return args


def test_the_flag_parses_to_the_exact_path_under_windows_argv_rules() -> None:
    cmd = f"sizing-assemble --json --relayed-ask-file {_relayed_ask_file_arg(_RECORD)}"
    assert _windows_argv(cmd)[-1] == _EXPECTED


def test_the_flag_parses_to_the_exact_path_under_posix_argv_rules() -> None:
    cmd = f"sizing-assemble --json --relayed-ask-file {_relayed_ask_file_arg(_RECORD)}"
    assert shlex.split(cmd)[-1] == _EXPECTED


def test_the_old_single_quoted_form_did_not_round_trip_under_windows_argv_rules() -> None:
    old = f"--relayed-ask-file {shlex.quote(_RECORD + '/' + RELAYED_ASK_FILE)}"
    assert _windows_argv(old)[-1] != _EXPECTED
    assert _windows_argv(old)[1].startswith("'")


def test_a_path_double_quotes_cannot_hold_still_round_trips_under_posix_rules() -> None:
    record = "/home/a$b/repo/state/warp/run-1"
    assert shlex.split(f"--f {_relayed_ask_file_arg(record)}")[-1] == f"{record}/{RELAYED_ASK_FILE}"


def test_a_plain_posix_path_is_emitted_bare() -> None:
    assert _relayed_ask_file_arg("/repo/state/warp/r") == f"/repo/state/warp/r/{RELAYED_ASK_FILE}"


def test_the_composed_scout_command_carries_the_windows_safe_flag() -> None:
    kw = dict(
        repo_root=_WIN_ROOT, prompt="do it", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", run_base_sha="a" * 40, ask_source="relayed", **REVIEW_KW,
    )
    with mock.patch.object(ask_compose._emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9):
        script = compose_ask_script(**kw)
    assert "--relayed-ask-file" in script
    assert f"'{_DRIVE}" not in script.split("--relayed-ask-file", 1)[1][:8]
    assert f'"{_POSIX_ROOT}/' in script or f'\\"{_POSIX_ROOT}/' in script
