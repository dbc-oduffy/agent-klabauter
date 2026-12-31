"""The `agent_leg_remote` command the staged ask script hands a row agent parses with `--leg`, `--prompt-file` and `--out` set, or the prefix says the row is not placeable."""
from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Optional

import pytest

from coordinator_core.ops import agent_leg_remote
from coordinator_core.ops.dispatch_emit import ask_compose, emit, script_minify, script_rename
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root
from coordinator_core.win_portability import no_console_creationflags

_REPO_ROOT = Path(__file__).resolve().parents[4].as_posix()
_RUN_ID = "ask-probe-000000-with-a-long-run-id-aaaaaaaaaaaaaaaaaaaaaaaaa"
_MODULE = "coordinator_core.ops.agent_leg_remote"
_AFTER_PROSE = "contract status line is.\n\n"
_NOT_PLACEABLE = re.compile(r"not[ -]placeable", re.IGNORECASE)
_SCHEMA = ["--schema-name", "falsifier_integrity_result"]

_WRITES_40 = [f"coordinator_core/ops/pkg_{n}/a module {n}.py" if n % 2 else f"src/f{n}.py" for n in range(40)]
_CASES = {
    "plain": ("executor", "", {"id": "C1", "brief_path": "scratch/b.md", "model": "sonnet", "writes": ["a.py"]}),
    "windows_brief_path": (
        "executor", "", {"id": "C1", "brief_path": "scratch\\my briefs\\C1.md", "model": "sonnet", "writes": ["a.py"]}),
    "forty_writes": ("executor", "", {"id": "C1", "brief_path": "scratch/b.md", "model": "sonnet", "writes": _WRITES_40}),
    "review_with_schema": ("review", _SCHEMA, {"id": "C1", "brief_path": "scratch/b.md", "model": "sonnet"}),
    "missing_brief_path": ("executor", "", {"id": "C1", "model": "sonnet", "writes": ["a.py"]}),
}


def _compose(residual: bool) -> str:
    assert resolve_plugin_root(), "plugin root did not resolve; plan-blitz.mjs is unreachable"
    mp = pytest.MonkeyPatch()
    mp.setenv("CLAUDE_PLUGIN_ROOT", resolve_plugin_root())
    mp.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    mp.setattr(script_rename, "shorten_identifiers", lambda script, _reserved: script)
    mp.setattr(script_minify, "minify_code", lambda script, _protected: script)
    if not residual:
        mp.setattr(ask_compose, "_stage_residual_runs", lambda script, _stager: script)
    try:
        return ask_compose.compose_ask_script(
            repo_root=_REPO_ROOT, prompt="probe ask", sizing_rel=None, run_id=_RUN_ID, session_id="probe",
            staged_out={}, **REVIEW_KW,
        )
    finally:
        mp.undo()


@pytest.fixture(scope="module")
def staged_script() -> str:
    return _compose(residual=True)


@pytest.fixture(scope="module")
def script_without_residual_staging() -> str:
    return _compose(residual=False)


_CONST_LINE = re.compile(r"^const (?:_PFC?\d+|_RX0|_readStagedPrompt|_placeRunRules|_placeOutcome) = .*;$", re.MULTILINE)


def _prefix(script: str, leg: str, extra: str, row: dict) -> str:
    """The prefix the composed script's own `_placeLeg` hands the row agent for ``row``, its staged-prompt reader as the script declares it."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    start = script.index("const _placeLeg = async")
    placer = script[start : script.index("\n};\n", start) + 3]
    program = (
        "\n".join(_CONST_LINE.findall(script)) + "\n(async () => {\n"
        f"const r = {json.dumps(row)};\n{placer}\nlet got = null;\n"
        f"await _placeLeg({json.dumps(leg)}, {json.dumps(extra)}, (p) => {{ got = p; return 'LOCAL'; }});\n"
        "console.log(JSON.stringify({ prefix: got }));\n"
        "})().catch((e) => { console.log(JSON.stringify({ threw: String(e) })); });\n"
    )
    out = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags()
    )
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.strip().splitlines()[-1])
    assert "threw" not in got, got
    return got["prefix"]


def _command(prefix: str) -> Optional[str]:
    """The command text between the instruction prose and the `----` rule, or None when the prefix carries no command."""
    if _AFTER_PROSE not in prefix:
        return None
    tail = prefix.rsplit(_AFTER_PROSE, 1)[1].split("\n\n----\n\n")[0]
    return tail if _MODULE in tail else None


def decode_token(token: str) -> list[str]:
    """The argv list a `--argv` token carries: unpadded base64url of the UTF-8 bytes of a JSON list of strings."""
    assert re.fullmatch(r"[A-Za-z0-9_-]+", token), f"the token is not shell-inert: {token[:80]}"
    return json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)).decode("utf-8"))


def _argv_after_module(tokens: list[str]) -> list[str]:
    """The decoded argv list the command's single `--argv` token carries."""
    assert _MODULE in tokens, f"the command does not name {_MODULE}: {tokens[:6]}"
    rest = tokens[tokens.index(_MODULE) + 1 :]
    assert len(rest) == 2 and rest[0] == "--argv", f"the command is not `--argv <one token>`: {rest[:6]}"
    return decode_token(rest[1])


def _parse(argv: list[str]):
    """Parse ``argv`` as `agent_leg_remote.main` does and return the namespace, failing on a parse error or a missing required arg."""
    try:
        args = agent_leg_remote._parser().parse_args(argv)
    except ValueError as exc:
        pytest.fail(f"agent_leg_remote: bad arguments: {exc}; argv={argv[:12]}")
    assert args.leg and args.prompt_file and args.out, "agent_leg_remote: --leg, --prompt-file and --out are required"
    return args


_PS_TOKENS = (
    "$e = $null; $t = $null\n"
    "$ast = [System.Management.Automation.Language.Parser]::ParseInput($env:LEG_COMMAND, [ref]$t, [ref]$e)\n"
    "$els = $ast.EndBlock.Statements[0].PipelineElements[0].CommandElements\n"
    "$vals = @($els | ForEach-Object { if ($_ -is [System.Management.Automation.Language.StringConstantExpressionAst]) "
    "{ $_.Value } elseif ($_ -is [System.Management.Automation.Language.ExpandableStringExpressionAst]) "
    "{ $_.Value } else { $_.Extent.Text } })\n"
    "ConvertTo-Json -Compress -InputObject @{ errors = $e.Count; tokens = $vals }\n"
)


def _powershell_tokens(command: str) -> list[str]:
    pwsh = shutil.which("pwsh")
    if pwsh is None:
        pytest.skip("pwsh not on PATH")
    out = subprocess.run(
        [pwsh, "-NoProfile", "-NonInteractive", "-Command", "-"], input=_PS_TOKENS, capture_output=True, text=True,
        encoding="utf-8", timeout=60, env={**os.environ, "LEG_COMMAND": command}, **no_console_creationflags(),
    )
    assert out.returncode == 0, out.stderr
    clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out.stdout)
    body = json.loads([line for line in clean.splitlines() if line.startswith("{")][-1])
    assert body["errors"] == 0, f"PowerShell parse errors in the command: {command[:300]}"
    return body["tokens"]


def _assert_placed_or_not_placeable(prefix: str, row: dict, parse_tokens):
    command = _command(prefix)
    if command is None:
        assert _NOT_PLACEABLE.search(prefix), "no command and no explicit not-placeable line in the prefix"
        return
    args = _parse(_argv_after_module(parse_tokens(command)))
    assert args.prompt_file != "undefined", "the command points --prompt-file at a row with no brief_path"
    return args


@pytest.mark.parametrize("case", list(_CASES))
def test_the_staged_placed_leg_command_parses_under_bash_quoting(staged_script, case):
    leg, extra, row = _CASES[case]
    prefix = _prefix(staged_script, leg, extra, row)
    assert "in full and follow it as the rest of this brief" not in (_command(prefix) or ""), (
        "a staged-prompt pointer sits inside the command"
    )
    args = _assert_placed_or_not_placeable(prefix, row, lambda c: shlex.split(c, posix=True))
    if args is not None:
        assert args.leg == leg and args.prompt_file == row["brief_path"]
        assert args.writes == (row.get("writes", []) if leg == "executor" else [])
        assert args.schema_name == ("falsifier_integrity_result" if leg == "review" else None)
        assert args.out.endswith(f"/{leg}-C1.result.json") and args.run_id == _RUN_ID


@pytest.mark.parametrize("case", list(_CASES))
def test_the_staged_placed_leg_command_parses_under_the_powershell_parser(staged_script, case):
    leg, extra, row = _CASES[case]
    prefix = _prefix(staged_script, leg, extra, row)
    _assert_placed_or_not_placeable(prefix, row, _powershell_tokens)


def test_a_composed_token_with_percent_and_non_ascii_round_trips_through_the_production_decoder(staged_script):
    row = {"id": "C1", "brief_path": "scratch/a%20b%7B%7D-é-日本.md", "model": "sonnet", "writes": ["x%41.py"]}
    command = _command(_prefix(staged_script, "executor", "", row))
    token = shlex.split(command, posix=True)[-1]
    decoded = agent_leg_remote._decode_argv_token(token)
    assert decoded == decode_token(token)
    assert row["brief_path"] in decoded and "x%41.py" in decoded
    assert agent_leg_remote._parser().parse_args(decoded).prompt_file == row["brief_path"]


def test_a_row_with_no_brief_path_is_not_handed_a_command_naming_undefined(script_without_residual_staging):
    leg, extra, row = _CASES["missing_brief_path"]
    prefix = _prefix(script_without_residual_staging, leg, extra, row)
    _assert_placed_or_not_placeable(prefix, row, lambda c: shlex.split(c, posix=True))


def test_a_command_run_is_never_prose_to_the_residual_staging_pass():
    """Cause pin: the command's literal head has three or more words and no backslash; only its `--flag` token keeps it inline."""
    command_run = f"python -m {_MODULE} --argv "
    assert not ask_compose._prose_like(command_run)
    assert ask_compose._prose_like("do the brief below as written and report")


_POINTER_CALL = re.compile(r"_readStagedPrompt\('p-[0-9a-f]+'\)")
_PF_CONST = re.compile(r"^const (_PFC?\d+) = ('(?:[^'\\\n]|\\.)*');$", re.MULTILINE)
_LITERAL_BEFORE = re.compile(r"('(?:[^'\\\n]|\\.)*'|\"(?:[^\"\\\n]|\\.)*\"|`(?:[^`\\]|\\.)*`)\s*\+\s*$")
_CONST_BEFORE = re.compile(r"\b(_PFC?\d+)\s*\+\s*$")


def _text_before_pointer(script: str, call: "re.Match[str]", consts: dict[str, str]) -> Optional[str]:
    """The source body of the literal joined directly before the staged-prompt read at ``call``, or None when a dynamic operand or the start of an expression precedes it."""
    before = script[max(0, call.start() - 400) : call.start()]
    literal, const = _LITERAL_BEFORE.search(before), _CONST_BEFORE.search(before)
    if const and (not literal or const.start() >= literal.start()):
        body = consts.get(const.group(1))
        return None if body is None else body[1:-1]
    return literal.group(1)[1:-1] if literal else None


def _pointer_predecessors(script: str) -> list[tuple[str, str]]:
    """Every staged-prompt read in ``script`` that a literal precedes: ``(context, preceding literal body)``."""
    consts = dict(_PF_CONST.findall(script))
    found = []
    for call in _POINTER_CALL.finditer(script):
        body = _text_before_pointer(script, call, consts)
        if body is not None:
            found.append((script[max(0, call.start() - 70) : call.end()], body))
    return found


def test_the_default_composed_script_declares_the_staged_pointer_reader_and_calls_it(staged_script):
    assert "const _readStagedPrompt = " in staged_script
    assert _pointer_predecessors(staged_script), "the default compose staged no prompt run behind a literal"


def test_no_staged_read_pointer_follows_a_non_newline_character_in_the_default_compose(staged_script):
    offenders = [ctx for ctx, body in _pointer_predecessors(staged_script) if body and not body.endswith("\\n")]
    assert not offenders, f"{len(offenders)} `Read <record_dir>/prompts/` pointers follow a non-newline char; first: {offenders[:3]}"


def test_no_staged_read_pointer_follows_a_double_quote_or_colon_in_the_default_compose(staged_script):
    offenders = [ctx for ctx, body in _pointer_predecessors(staged_script) if body.rstrip(" ").endswith(('"', ":"))]
    assert not offenders, f"a pointer splits a JSON line or label after a quote or colon: {offenders[:3]}"


def test_the_pointer_check_refuses_a_mid_sentence_pointer_and_accepts_an_own_line_one():
    mid = "const _PF1 = 'x';\nreturn 'pick its exit: ' + _readStagedPrompt('p-0123456789abcdef');"
    own = "const _PF1 = 'x';\nreturn 'pick its exit.\\n' + _readStagedPrompt('p-0123456789abcdef');"
    colon = "return '{\"error\": ' + _readStagedPrompt('p-0123456789abcdef');"
    assert [b for _, b in _pointer_predecessors(mid)] == ["pick its exit: "]
    assert [b for _, b in _pointer_predecessors(own)] == ["pick its exit.\\n"]
    assert [b.rstrip(" ")[-1] for _, b in _pointer_predecessors(colon)] == [":"]


@pytest.mark.parametrize("case", list(_CASES))
def test_a_default_composed_placed_leg_command_is_one_whole_line_ending_at_its_token(staged_script, case):
    leg, extra, row = _CASES[case]
    prefix = _prefix(staged_script, leg, extra, row)
    command = _command(prefix)
    if command is None:
        assert _NOT_PLACEABLE.search(prefix)
        return
    assert "\n" not in command and command == command.strip()
    assert prefix.rsplit(_AFTER_PROSE, 1)[1].startswith(command), "the command does not start its own line after the prose"
    assert re.search(r" --argv [A-Za-z0-9_-]+$", command), f"the command does not end at its base64 token: {command[-80:]}"
    argv = _argv_after_module(shlex.split(command, posix=True))
    args = _parse(argv)
    assert args.leg == leg and args.prompt_file == row["brief_path"] and args.out
