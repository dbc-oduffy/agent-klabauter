"""ask_compose: a scout whose sizing-assemble exec is unproven or refused is assembled by the engine op; a declined exec halts exec_refused."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import HALT_EXEC_REFUSED, OP_SIZING_ASSEMBLE_SCOUTED
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SPAN_START = "  const _q = "
_SPAN_END = "  let _gate = "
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


def _stub_wrap(text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


def _compose(**over) -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW, **over,
    )


def _span(script: str) -> str:
    start = script.index(_SPAN_START)
    gate = script.index(_SPAN_END)
    return script[start : script.index("\n", gate)]


_BB_DECL = re.compile(r"^const _BB\d+ = (?:`(?:[^`\\]|\\.)*`|[^\n]*?);$", re.M)


def _prelude(script: str) -> str:
    """The script's top-level `_BBn` brief-body consts, which the scout span's prompts reference."""
    return "\n".join(m.group(0) for m in _BB_DECL.finditer(script))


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
        "const _ops = [];\n"
        + _prelude(script)
        + "\nlet _ragBlock = '';\n"
        + engine_js
        + f"const _replies = {json.dumps([first, *replies])};\n"
        "const _calls = [];\n"
        "const agent = async (p, o) => { _calls.push({ prompt: String(p), label: o.label }); return _replies.shift(); };\n"
        "(async () => {\n"
        + _span(script)
        + "\nconsole.log(JSON.stringify({ halted: _halted, gate: _gate, calls: _calls, ops: _ops }));\n"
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


def test_a_ran_scout_exit_still_halts_on_its_own_observed_exit_and_skips_the_engine(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exec_status": "ran", "exit_code": 2, "stdout": "boom", "stderr": "bad"}, _OK_ENGINE, [], tmp_path)
    assert out["ops"] == []
    assert "sizing-assemble failed (exit 2)" in out["halted"]["reason"]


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
