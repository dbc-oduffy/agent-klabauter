"""The commit and halt-commit prompts keep the land_run command inline beside the params carrier, never behind a staged pointer."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import MIN_STAGE_BYTES, bind_script_literals, stage_literal_runs
from coordinator_core.ops.dispatch_emit.land_run_contract import OP_NAME
from coordinator_core.ops.dispatch_emit.terminal_commit_params_channel import LINE_PREFIX, PARAMS_LINE_JS, prompt_params
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.workflow_scaffold import _js_string_literal
from coordinator_core.win_portability import no_console_creationflags

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_COMMAND = re.compile(rf"coordinator-invoke {re.escape(OP_NAME)} --params-file \S+ --repo \S+")
_CARRIER = "_terminalCommitParamsLine({"
_MARKERS = (f"{_CARRIER} ..._nextAction.params", "async function _commitHaltRecord()")
_EVAL_BINDINGS = {
    "_runId": json.dumps("run-1"),
    "_RUN_TOKEN": json.dumps("tok"),
    "_nextAction": "{ params: {}, kind: 'terminal_commit' }",
    "_consumedReturns": "{}",
    "_testResult": "null",
    "_retestAttempts": "0",
    "_retestWitness": "null",
    "_docs": "null",
    "_halted": "{ halted: 'ledger-check' }",
    "_recoveryRecordDoc": "{}",
    "_planRel": "null",
    "_haltRunOutcome": "null",
}


def _compose(monkeypatch: pytest.MonkeyPatch) -> tuple[str, dict[str, str]]:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    sink: dict[str, str] = {}
    script = compose_ask_script(
        repo_root="REPO",
        prompt=None,
        sizing_rel="state/sizings/x.yaml",
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs",
        staged_out=sink,
        in_run_commit=True,
        **REVIEW_KW,
    )
    return script, sink


def _agent_line(script: str, marker: str) -> str:
    at = script.index(marker)
    start = script.rfind("\n", 0, at) + 1
    return script[start : script.index("\n", at)]


def _prompt_expr(line: str) -> str:
    """The first argument of the line's `agent(` call: the prompt expression the leg evaluates."""
    i = line.index("agent(") + len("agent(")
    depth = 0
    quote = ""
    escaped = False
    for j, c in enumerate(line[i:], i):
        if quote:
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == quote:
                quote = ""
        elif c in "'\"`":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            if depth == 0:
                raise AssertionError("agent() prompt argument did not close")
            depth -= 1
        elif c == "," and depth == 0:
            return line[i:j]
    raise AssertionError("agent() prompt argument not found")


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_default_compose_keeps_the_land_run_command_inline_before_the_one_carrier(monkeypatch) -> None:
    def _eval_prompt(expr: str) -> str:
        node = shutil.which("node")
        if node is None:
            pytest.fail("node unavailable")
        bindings = dict(_EVAL_BINDINGS)
        functions: list[str] = []
        reserved = set(bindings) | {"_terminalCommitParamsLine", "_readStagedPrompt"}
        for name in set(re.findall(r"\b_[A-Za-z0-9_]+\b", expr)):
            if name in reserved:
                continue
            reserved.add(name)
            if re.search(rf"\b{name}\s*\(", expr):
                functions.append(f"function {name}() {{ return ''; }}")
            else:
                bindings[name] = "''"
        reader = (
            "const _readStagedPrompt = (n) => 'Read RECORD/prompts/' + n + "
            "'.md in full and follow it as the rest of this brief.\\n';"
        )
        decls = "\n".join(f"const {name} = {value};" for name, value in bindings.items())
        prog = "\n".join([PARAMS_LINE_JS, decls, reader, *functions, f"process.stdout.write(String({expr}));"])
        out = subprocess.run(
            [node, "-"],
            input=prog.encode("utf-8"),
            capture_output=True,
            timeout=30,
            **no_console_creationflags(),
        )
        if out.returncode != 0:
            raise AssertionError(out.stderr.decode("utf-8", errors="replace"))
        return out.stdout.decode("utf-8")

    script, sink = _compose(monkeypatch)
    delivered = bind_script_literals(script)
    assert not any(_COMMAND.search(body) for body in sink.values()), "the command was staged into a prompt file"
    assert sink, "nothing staged: the exemption must not switch staging off"
    for marker in _MARKERS:
        line = _agent_line(delivered, marker)
        assert line.count(_CARRIER) == 1
        ahead = line[: line.index(_CARRIER)]
        assert _COMMAND.search(ahead), "the command is not inline ahead of the carrier"
        prompt = _eval_prompt(_prompt_expr(line))
        assert _COMMAND.search(prompt), "the evaluated prompt does not carry the command"
        assert prompt.index("coordinator-invoke") < prompt.index(LINE_PREFIX)
        carriers = [ln.strip() for ln in prompt.split("\n") if ln.strip().startswith(LINE_PREFIX)]
        assert len(carriers) == 1
        decoded = prompt_params(prompt)
        assert decoded is not None
        assert decoded["run_id"] == "run-1"
        assert decoded["run_token"] == "tok"
        assert decoded["script_path"] == "scratch/warp/x.mjs"


def test_a_run_holding_the_command_keeps_it_inline_and_stages_the_prose_before_it() -> None:
    head = "h" * (MIN_STAGE_BYTES + 50)
    command = f"coordinator-invoke {OP_NAME} --params-file /r/p.json --repo /r"
    js = _js_string_literal(f"{head}\n\n{command}\n\nThe params are in the file.\n\n") + " + carrier(x)"
    sink: dict[str, str] = {}

    def stager(name: str, text: str) -> str:
        sink[name] = text
        return _js_string_literal(f"<<{name}>>")

    out = stage_literal_runs(js, "p", stager)
    assert sink == {"p": head + "\n\n"}
    assert command in out and "carrier(x)" in out


def test_the_same_prose_without_the_command_is_still_staged_whole() -> None:
    text = "h" * (MIN_STAGE_BYTES + 50) + "\n\nrun `coordinator-invoke dispatch.other --repo /r`\n\nmore.\n\n"
    sink: dict[str, str] = {}

    def stager(name: str, text: str) -> str:
        sink[name] = text
        return _js_string_literal(f"<<{name}>>")

    out = stage_literal_runs(_js_string_literal(text) + " + carrier(x)", "p", stager)
    assert sink == {"p": text}
    assert "dispatch.other" not in out


def test_a_template_holding_the_command_keeps_it_inline_and_stages_the_prose_before_it() -> None:
    head = "h " * ((MIN_STAGE_BYTES // 2) + 10)
    command = f"coordinator-invoke {OP_NAME} --params-file /r/p.json --repo /r"
    text = f"{head}\n\n{command}\n\nThe params are in the file.\n\n"
    sink: dict[str, str] = {}

    def stager(name: str, text: str) -> str:
        sink[name] = text
        return _js_string_literal(f"<<{name}>>")

    out = stage_literal_runs("`" + text + "${carrier}`", "p", stager)
    assert sink == {"p": head + "\n\n"}
    assert command in out and "${" in out
