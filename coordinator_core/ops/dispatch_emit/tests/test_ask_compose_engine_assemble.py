"""ask_compose: a scout whose sizing-assemble exec is unproven or refused is assembled by the engine op; a refused exec halts exec_refused; a not_run with no shell call is re-asked once, then halts scout_no_shell_call."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import EXIT_CRITERION_REFUSAL_HEAD, REMEDIATION_MARKER, compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_EXEC_REFUSED, HALT_SCOUT_NO_SHELL_CALL, OP_SIZING_ASSEMBLE_SCOUTED
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SPAN_START = "  const _q = "
_SPAN_END = "  const _pmExit = "
_DENY = "This command requires approval"
_FULL = {
    "tshirt": "M",
    "intent": "add a thing",
    "name": "my-thing",
    "premise_provenance": "read",
    "premise_evidence": "the ask text",
    "exit_criterion": "tests covering touched files pass",
    "writes": ["a/b.py"],
}
_REFUSED = {**_FULL, "exec_status": "refused", "exec_refusal": _DENY, "exit_code": 126}
_OBSERVED = {
    "exit_code": 0, "stdout": '{"route": "plan"}', "stderr": "", "sizing_present": True,
    "decision": {"route": "plan"},
}
_CRITERION_REFUSAL = {
    "exit_code": 2,
    "stdout": "",
    "stderr": f"{EXIT_CRITERION_REFUSAL_HEAD} names no test tier\n{REMEDIATION_MARKER}",
    "sizing_present": False,
    "decision": None,
}
_APPETITE_REFUSAL = {
    "exec_status": "ran",
    "exit_code": 2,
    "stderr": "sizing-assemble: --research-appetite must be one of ('small', 'medium', 'large'), got 'standard'",
}
_RESEARCH = {"class": "scouts", "appetite": "standard"}
_REWORD_REFUSED = {
    "exit_criterion": "tests covering touched files pass on the fast tier",
    "exec_status": "refused", "exec_refusal": "reword exec: " + _DENY,
}


def _stub_wrap(text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


def _compose(**over) -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW, **over,
    )


def _span(script: str) -> str:
    start = script.index(_SPAN_START)
    return script[start : script.index(_SPAN_END, start)]


_SHARED_DECL = re.compile(r"^const _(?:BB|PF|SJ)\d+ = (?:`(?:[^`\\]|\\.)*`|[^\n]*?);$", re.M)


def _prelude(script: str) -> str:
    """Bindings outside the span that its scout prompts reference."""
    gate_owner = next(line for line in script.splitlines() if line.startswith("  function _hostGateOwner()"))
    refire = re.findall(r"^const _refireCmd = .*;$", script, re.M)
    return "\n".join([gate_owner, *refire, *(m.group(0) for m in _SHARED_DECL.finditer(script))])


def _drive(first: dict, engine: str | None, replies: list[dict], tmp_path: Path, **compose) -> dict:
    """Runs the composed scout span with `agent` replaying `first` then `replies`; `engine` is the JS body of engineOp or None."""
    if not shutil.which("node"):
        pytest.skip("node not installed")
    script = _compose(**compose)
    engine_js = (
        f"const engineOp = async (op, params) => {{ if (op !== {json.dumps(OP_SIZING_ASSEMBLE_SCOUTED)}) return null; "
        f"_ops.push({{ op, params }}); {engine} }};\n"
        if engine else ""
    )
    prog = (
        "let _halted = null, _writes = [], _gated = [], _sizingRel = null;\n"
        "const _runId = 'run-1', REPO_ROOT = '/r', _SESSION_ID = null, _crossRepoApproved = false;\n"
        "const _agentDefsClause = () => ''; const _agentHead = () => ''; const _agentRead = () => ''; const _briefPrecedenceTail = '';\n"
        "const phase = () => {};\n"
        "const _RUN_TOKEN = 'tok';\n"
        "const _ops = [];\n"
        "const _logs = []; const log = (message) => _logs.push(message);\n"
        + _prelude(script)
        + "\nlet _ragBlock = '';\n"
        + engine_js
        + f"const _replies = {json.dumps([first, *replies])};\n"
        "const _calls = [];\n"
        "const agent = async (p, o) => { _calls.push({ prompt: String(p), label: o.label }); return _replies.shift(); };\n"
        "(async () => {\n"
        + _span(script)
        + "\nconsole.log(JSON.stringify({ halted: _halted, sizingRel: _sizingRel, calls: _calls, ops: _ops, logs: _logs }));\n"
        "})().catch((e) => { console.log(JSON.stringify({ error: String(e && e.stack) })); });\n"
    )
    f = tmp_path / "t.js"
    f.write_text(prog, encoding="utf-8")
    out = subprocess.run(
        ["node", str(f)], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    result = json.loads(out.strip().splitlines()[-1])
    assert "error" not in result, result.get("error")
    return result


_OK_ENGINE = f"return {json.dumps(_OBSERVED)};"
_APPETITE_ADVISORY = "Advisory: scout research appetite 'standard' is invalid. Using medium."
_RECOVERED_ENGINE = f"return {json.dumps({**_OBSERVED, 'stderr': _APPETITE_ADVISORY + chr(10)})};"


def test_a_refused_exec_with_values_is_assembled_by_the_engine_op_and_never_halts_on_the_scout_exit(tmp_path: Path) -> None:
    out = _drive(_REFUSED, _OK_ENGINE, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    assert [o["op"] for o in out["ops"]] == [OP_SIZING_ASSEMBLE_SCOUTED]
    params = out["ops"][0]["params"]
    assert params["run_id"] == "run-1" and params["fields"]["name"] == "my-thing"
    assert params["write"].startswith("state/sizings/") and not params["write"].startswith("/")
    assert out["halted"] is None
    assert "exit 126" not in json.dumps(out)


def test_an_unproven_exit_zero_scout_reply_is_assembled_by_the_engine_op_before_any_retry(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exit_code": 0, "stdout": "not run", "stderr": ""}, _OK_ENGINE, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    assert len(out["ops"]) == 1 and out["halted"] is None


def test_the_engine_observed_non_zero_exit_is_the_halt_exit(tmp_path: Path) -> None:
    engine = 'return { exit_code: 2, stdout: "", stderr: "bad flag", sizing_present: false, decision: null };'
    out = _drive(_REFUSED, engine, [], tmp_path)
    assert "sizing-assemble failed (exit 2)" in out["halted"]["reason"]
    assert out["halted"]["detail"] == "bad flag"


@pytest.mark.parametrize("engine", ["throw new Error('op unavailable');", "return { error: 'x' };"], ids=["throws", "no-exit"])
def test_an_engine_op_failure_halts_exec_refused_carrying_both_texts(engine, tmp_path: Path) -> None:
    out = _drive(_REFUSED, engine, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    halted = out["halted"]
    assert halted["halted"] == HALT_EXEC_REFUSED
    assert _DENY in halted["detail"] and ("op unavailable" in halted["detail"] or "no observed exit_code" in halted["detail"])
    assert "exit 126" not in json.dumps(halted)


@pytest.mark.parametrize("status", ["refused", "not_run"])
def test_with_no_engine_path_a_declined_exec_halts_exec_refused_with_the_deny_text(status, tmp_path: Path) -> None:
    first = {**_FULL, "exec_status": status, "exec_refusal": _DENY, "exit_code": 126}
    out = _drive(first, None, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    halted = out["halted"]
    assert halted["halted"] == HALT_EXEC_REFUSED
    assert halted["detail"] == _DENY and "126" not in halted["reason"]


def test_a_not_run_reply_with_a_full_sizing_and_no_shell_call_goes_to_the_engine_op_before_any_re_ask(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exec_status": "not_run"}, _OK_ENGINE, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    assert len(out["ops"]) == 1 and out["halted"] is None


def test_a_not_run_reply_with_no_shell_call_and_no_engine_path_halts_scout_no_shell_call_not_exec_refused(tmp_path: Path) -> None:
    first = {**_FULL, "exec_status": "not_run"}
    out = _drive(first, None, [first], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-retry"]
    assert out["halted"]["halted"] == HALT_SCOUT_NO_SHELL_CALL
    assert "return 1" in out["halted"]["detail"] and "return 2" in out["halted"]["detail"]


def test_a_ran_scout_exit_still_halts_on_its_own_observed_exit_and_skips_the_engine(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exec_status": "ran", "exit_code": 2, "stdout": "boom", "stderr": "bad"}, _OK_ENGINE, [], tmp_path)
    assert out["ops"] == []
    assert "sizing-assemble failed (exit 2)" in out["halted"]["reason"]


@pytest.mark.parametrize("assembly", [_APPETITE_REFUSAL, {"exec_status": "not_run"}], ids=["refused", "fields-only"])
def test_scout_with_invalid_research_appetite_reaches_engine_assembly(tmp_path: Path, assembly: dict) -> None:
    scout = {**_FULL, **assembly, "research": _RESEARCH}
    out = _drive(scout, _RECOVERED_ENGINE, [], tmp_path)
    assert [call["label"] for call in out["calls"]] == ["size"]
    assert "`research.appetite` to `small`, `medium` or `large`" in out["calls"][0]["prompt"]
    assert [call["params"]["fields"]["research"] for call in out["ops"]] == [_RESEARCH]
    assert out["sizingRel"] == out["ops"][0]["params"]["write"]
    assert out["logs"] == [_APPETITE_ADVISORY]
    assert out["halted"] is None



def test_scout_argv_appetite_refusal_reassembles_valid_structured_research(tmp_path: Path) -> None:
    research = {"class": "corpus", "appetite": "medium", "depth": "standard", "sources": ["repo"]}
    scout = {**_FULL, **_APPETITE_REFUSAL, "research": research}

    out = _drive(scout, _OK_ENGINE, [], tmp_path)

    assert [call["label"] for call in out["calls"]] == ["size"]
    assert [call["params"]["fields"]["research"] for call in out["ops"]] == [research]
    assert out["halted"] is None


def test_relayed_ask_repairs_a_scouts_conflicting_flags_with_one_engine_assembly(tmp_path: Path) -> None:
    first = {**_FULL, "gated": [], "exec_status": "ran", "exit_code": 2, "sizing_present": False,
             "stderr": "sizing-assemble: --relayed-ask-file needs --write and excludes --no-verbatims\n"}
    out = _drive(first, _OK_ENGINE, [], tmp_path, ask_source="relayed")
    assert [c["label"] for c in out["calls"]] == ["size"]
    assert len(out["ops"]) == 1
    assert out["ops"][0]["params"]["relayed_ask_file"].endswith("/relayed-ask.md")
    assert out["halted"] is None


def test_a_refused_reply_without_a_full_sizing_does_not_reach_the_engine_op(tmp_path: Path) -> None:
    first = {"exec_status": "refused", "exec_refusal": _DENY}
    out = _drive(first, _OK_ENGINE, [], tmp_path)
    assert out["ops"] == [] and out["halted"]["halted"] == HALT_EXEC_REFUSED


def test_the_scout_prompt_asks_for_exec_status_and_no_exit_code_on_a_refused_exec() -> None:
    script = _compose()
    assert "exec_status refused or not_run" in script and "exec_refusal" in script
    assert f"engineOp('{OP_SIZING_ASSEMBLE_SCOUTED}'" in script


def test_the_composed_op_params_are_accepted_by_the_real_op_handler(tmp_path: Path) -> None:
    mod = pytest.importorskip("coordinator_core.ops.dispatch_emit.sizing_assemble_scouted_op")
    out = _drive(_REFUSED, _OK_ENGINE, [], tmp_path)
    params = out["ops"][0]["params"]
    assert set(params) <= {"fields", "write", "run_id", "deliverable_id", "relayed_ask_file"}
    assert callable(getattr(mod, "_handler", None))


_REFUSE_THEN_OK = (
    f"if (_ops.length === 1) return {json.dumps(_CRITERION_REFUSAL)}; return {json.dumps(_OBSERVED)};"
)
_REFUSE_THEN_FAIL = (
    f"if (_ops.length === 1) return {json.dumps(_CRITERION_REFUSAL)}; throw new Error('op unavailable');"
)


def test_a_declined_reword_exec_is_reassembled_by_the_engine_op_over_the_reworded_criterion(tmp_path: Path) -> None:
    out = _drive(_REFUSED, _REFUSE_THEN_OK, [_REWORD_REFUSED], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-reword"]
    assert len(out["ops"]) == 2
    assert out["ops"][1]["params"]["fields"]["exit_criterion"] == _REWORD_REFUSED["exit_criterion"]
    assert out["ops"][1]["params"]["write"].startswith("state/sizings/")
    assert out["halted"] is None
    assert "exit undefined" not in json.dumps(out)


def test_a_declined_reword_exec_with_a_failing_engine_op_halts_exec_refused_naming_refusal_and_op_error(tmp_path: Path) -> None:
    out = _drive(_REFUSED, _REFUSE_THEN_FAIL, [_REWORD_REFUSED], tmp_path)
    halted = out["halted"]
    assert halted["halted"] == HALT_EXEC_REFUSED
    assert _REWORD_REFUSED["exec_refusal"] in halted["detail"] and "op unavailable" in halted["detail"]
    assert "exit undefined" not in json.dumps(halted)


def test_a_declined_reword_exec_with_no_engine_path_halts_exec_refused_never_exit_undefined(tmp_path: Path) -> None:
    first = {**_FULL, "exec_status": "ran", "exit_code": 2, "stdout": "", "stderr": _CRITERION_REFUSAL["stderr"]}
    out = _drive(first, None, [_REWORD_REFUSED], tmp_path)
    assert out["halted"]["halted"] == HALT_EXEC_REFUSED
    assert _REWORD_REFUSED["exec_refusal"] in out["halted"]["detail"]
    assert "exit undefined" not in json.dumps(out["halted"])


def test_a_ran_reword_with_an_observed_exit_skips_the_engine_op(tmp_path: Path) -> None:
    first = {**_FULL, "exec_status": "ran", "exit_code": 2, "stdout": "", "stderr": _CRITERION_REFUSAL["stderr"]}
    reword = {"exit_criterion": "tests pass on the fast tier", "exec_status": "ran", "exit_code": 3, "stdout": "", "stderr": "still bad"}
    out = _drive(first, _OK_ENGINE, [reword], tmp_path)
    assert out["ops"] == []
    assert "sizing-assemble failed (exit 3)" in out["halted"]["reason"]


def test_reword_appetite_refusal_reassembles_with_reworded_criterion(tmp_path: Path) -> None:
    scout = {**_FULL, **_CRITERION_REFUSAL, "exec_status": "ran", "research": _RESEARCH}
    criterion = "The sizing is written and its research route is verified"
    out = _drive(scout, _RECOVERED_ENGINE, [{**_APPETITE_REFUSAL, "exit_criterion": criterion}], tmp_path)
    assert [call["label"] for call in out["calls"]] == ["size", "size-reword"]
    (call,) = out["ops"]
    fields = call["params"]["fields"]
    assert fields["exit_criterion"] == criterion and fields["research"] == _RESEARCH
    assert out["logs"] == [_APPETITE_ADVISORY]
    assert out["halted"] is None


_NOT_RUN = {"exec_status": "not_run", "exec_refusal": _DENY}
_NO_VALUES = {"exec_status": "ran"}


def test_a_valueless_first_reply_then_a_refused_retry_carrying_values_is_assembled_by_the_engine_op(tmp_path: Path) -> None:
    out = _drive(_NO_VALUES, _OK_ENGINE, [_REFUSED], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-retry"]
    assert len(out["ops"]) == 1 and out["ops"][0]["params"]["fields"]["name"] == "my-thing"
    assert out["halted"] is None
    assert "exit undefined" not in json.dumps(out)


def test_a_valueless_first_reply_then_a_refused_retry_with_a_failing_engine_op_halts_exec_refused(tmp_path: Path) -> None:
    out = _drive(_NO_VALUES, "throw new Error('op unavailable');", [_REFUSED], tmp_path)
    halted = out["halted"]
    assert halted["halted"] == HALT_EXEC_REFUSED
    assert _DENY in halted["detail"] and "op unavailable" in halted["detail"]
    assert "exit undefined" not in json.dumps(halted)


def test_a_not_run_then_refused_sequence_through_the_criterion_refusal_reword_never_halts_exit_undefined(tmp_path: Path) -> None:
    first = {**_FULL, "exec_status": "not_run", "exec_refusal": _DENY}
    out = _drive(first, _REFUSE_THEN_FAIL, [_REWORD_REFUSED], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-reword"]
    assert out["halted"]["halted"] == HALT_EXEC_REFUSED
    assert "op unavailable" in out["halted"]["detail"] and "exit undefined" not in json.dumps(out["halted"])


_REFUSING_SCOUT = {
    **_FULL, "tshirt": "XL", "exec_status": "not_run", "sizing_path": None, "arm": None,
    "halt": {"kind": "refusal", "refused": True, "reason": "structural RAG unverified"},
}


def test_a_scout_refusal_with_provisional_values_halts_with_its_refusal_and_never_reaches_the_engine_op(tmp_path: Path) -> None:
    out = _drive(_REFUSING_SCOUT, _OK_ENGINE, [], tmp_path)
    assert out["ops"] == []
    assert [c["label"] for c in out["calls"]] == ["size"]
    halted = out["halted"]
    assert halted["halted"] != HALT_SCOUT_NO_SHELL_CALL and halted["halted"] != HALT_EXEC_REFUSED
    assert "structural RAG unverified" in halted["detail"] and "refused the ask" in halted["reason"]


def test_a_bare_not_run_reply_without_a_structured_refusal_still_reaches_the_engine_op(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exec_status": "not_run", "halt": {"kind": "note"}}, _OK_ENGINE, [], tmp_path)
    assert len(out["ops"]) == 1 and out["halted"] is None


_SMART = "tests covering touched files pass for O\u2019Duffy\u2019s choice."
_SPLIT_ARG = {
    "exec_status": "ran", "exit_code": 2, "stdout": "", "sizing_present": False,
    "stderr": "sizing-assemble: unrecognized argument 'Duffys choice.'\n",
}
_PARSE_ERROR = {
    "exec_status": "ran", "exit_code": 1, "stdout": "", "sizing_present": False,
    "stderr": "ParserError: The string is missing the terminator: '.\n",
}


@pytest.mark.parametrize("refusal", [_SPLIT_ARG, _PARSE_ERROR], ids=["split-argument", "parse-error"])
def test_a_split_criterion_refusal_is_assembled_by_the_engine_op_over_the_intact_fields(tmp_path: Path, refusal: dict) -> None:
    out = _drive({**_FULL, "exit_criterion": _SMART, **refusal}, _OK_ENGINE, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    (call,) = out["ops"]
    assert call["params"]["fields"]["exit_criterion"] == _SMART
    assert out["halted"] is None


def test_a_split_criterion_refusal_on_the_reword_reply_is_assembled_by_the_engine_op(tmp_path: Path) -> None:
    first = {**_FULL, **_CRITERION_REFUSAL, "exec_status": "ran"}
    out = _drive(first, _OK_ENGINE, [{"exit_criterion": _SMART, **_SPLIT_ARG}], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-reword"]
    (call,) = out["ops"]
    assert call["params"]["fields"]["exit_criterion"] == _SMART
    assert out["halted"] is None


def test_a_split_criterion_refusal_without_an_engine_op_still_halts(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exit_criterion": _SMART, **_SPLIT_ARG}, None, [], tmp_path)
    assert out["ops"] == []
    assert "sizing-assemble failed (exit 2)" in out["halted"]["reason"]


def test_an_unrelated_exit_two_refusal_still_halts_without_the_engine_op(tmp_path: Path) -> None:
    first = {**_FULL, **_SPLIT_ARG, "stderr": "sizing-assemble: --tshirt must be one of XS, S\n"}
    out = _drive(first, _OK_ENGINE, [], tmp_path)
    assert out["ops"] == []
    assert "sizing-assemble failed (exit 2)" in out["halted"]["reason"]


def test_the_reword_and_retry_prompts_give_the_bash_and_powershell_commands() -> None:
    script = _compose()
    assert "const _qps = " in script and "const _psWord = " in script
    assert script.count("_reassembleCmdOf(") >= 4
    for needle in ("\\n\\nPowerShell:\\n", "U+2019", "run exactly the one command matching your worker shell"):
        assert needle in script


def test_the_retry_prompt_carries_both_commands_with_the_criterion_quoted_per_shell(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exit_criterion": _SMART, "exec_status": "ran", "exit_code": 0, "stdout": "not run", "stderr": ""},
                 None, [{**_FULL, "exit_criterion": _SMART, "exec_status": "ran", "exit_code": 0, "stdout": "{}", "sizing_present": True}], tmp_path)
    retry = next(c["prompt"] for c in out["calls"] if c["label"] == "size-retry")
    bash, powershell = retry.split("PowerShell:\n", 1)
    assert "--exit-criterion 'tests covering touched files pass for O\u2019Duffy\u2019s choice.'" in bash
    assert "--exit-criterion 'tests covering touched files pass for O\u2019\u2019Duffy\u2019\u2019s choice.'" in powershell
    assert "$env:COORDINATOR_SETTINGS_HOME" in powershell and "$env:COORDINATOR_SETTINGS_HOME" not in bash.split("Bash:\n", 1)[1]

