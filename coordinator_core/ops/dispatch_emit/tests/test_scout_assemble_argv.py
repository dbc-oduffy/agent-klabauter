"""scout_assemble_argv matches the JS flag builders; the ask scout schema reports a refused exec."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_contract as ac
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ASK_SCOUT_SCHEMA,
    EXEC_STATUSES,
    HALT_EXEC_REFUSED,
    NO_PLAN_HAND_OFF_FLAG,
    OP_SIZING_ASSEMBLE_SCOUTED,
    SCOUT_SCHEMA,
    WARP_RUN_FLAG,
    acceptance_rows_assemble_flags_js,
    design_route_assemble_flags_js,
    research_assemble_flags_js,
    scout_assemble_argv,
    scout_assemble_flags_js,
)

_FULL = {
    "tshirt": "S",
    "intent": "do the thing",
    "name": "the-thing",
    "premise_provenance": "read",
    "premise_evidence": "read a.py",
    "exit_criterion": "tests covering touched files pass",
    "jtbd_unclear": True,
    "well_trodden_step_change": True,
    "precedent": "novel",
    "boundary_in_notch": "no",
    "probe_signal": "raise",
    "scout_evidence": ["site one", "  ", "site two"],
    "research": {
        "class": "survey",
        "appetite": "small",
        "sources": ["s1", "s2"],
        "depth": "shallow",
        "targets": ["t1"],
        "seeds": ["x"],
        "questions": ["why?"],
    },
    "design_route": "reviewer",
    "acceptance_rows": [{"id": "A1", "text": "works"}],
}
_MIN = {k: _FULL[k] for k in ("tshirt", "intent", "name", "premise_provenance", "premise_evidence", "exit_criterion")}


def _js_argv(scout: dict, write_path: str, run_id: str, deliverable_id: str, relayed: str) -> list[str]:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    extra = f" + ' --deliverable-id ' + q({json.dumps(deliverable_id)})" if deliverable_id else ""
    expr = (
        "''"
        + scout_assemble_flags_js("_asmFields", "q", extra)
        + research_assemble_flags_js("_asmFields", "q")
        + design_route_assemble_flags_js("_asmFields", "q")
        + acceptance_rows_assemble_flags_js("_asmFields", "q")
        + f" + ' --write ' + q({json.dumps(write_path)}) + ' --warp-run ' + q({json.dumps(run_id)})"
        f" + ' --json ' + {json.dumps(NO_PLAN_HAND_OFF_FLAG)}"
        + (f" + ' --relayed-ask-file ' + q({json.dumps(relayed)})" if relayed else "")
    )
    prog = (
        "const q = (v) => JSON.stringify(String(v));\n"
        f"const _asmFields = {json.dumps(scout)};\n"
        f"console.log(JSON.stringify({expr}));\n"
    )
    out = subprocess.run(
        ["node", "-e", prog], capture_output=True, text=True, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    return shlex.split(json.loads(out.strip()))


@pytest.mark.spawns_process
@pytest.mark.cadence
@pytest.mark.parametrize("scout", [_FULL, _MIN], ids=["full", "minimal"])
@pytest.mark.parametrize("deliverable_id,relayed", [("", ""), ("D-1", "/r/relayed-ask.md")])
def test_argv_matches_js_builders(scout, deliverable_id, relayed):
    want = _js_argv(scout, "/s/x.yaml", "run-1", deliverable_id, relayed)
    got = scout_assemble_argv(
        scout, write_path="/s/x.yaml", run_id="run-1", deliverable_id=deliverable_id, relayed_ask_file=relayed
    )
    assert got == want


def test_argv_fixed_tail_and_optionals():
    argv = scout_assemble_argv(_MIN, write_path="/w", run_id="r")
    assert argv[-6:] == ["--write", "/w", WARP_RUN_FLAG, "r", "--json", NO_PLAN_HAND_OFF_FLAG]
    for flag in ("--relayed-ask-file", "--precedent", "--research-class", "--design-route", "--jtbd-unclear"):
        assert flag not in argv
    assert scout_assemble_argv(_MIN, write_path="/w", run_id="r", relayed_ask_file="/f")[-2:] == [
        "--relayed-ask-file", "/f",
    ]


def test_ask_schema_reports_exec_status_not_a_required_exit_code():
    props = ASK_SCOUT_SCHEMA["properties"]
    assert props["exec_status"]["enum"] == ["ran", "refused", "not_run"] == list(EXEC_STATUSES)
    assert props["exec_refusal"] == {"type": "string", "description": props["exec_refusal"]["description"]}
    assert "exit_code" not in ASK_SCOUT_SCHEMA["required"]
    assert ASK_SCOUT_SCHEMA["required"] == SCOUT_SCHEMA["required"]


def test_base_scout_schema_unchanged():
    assert "exec_status" not in SCOUT_SCHEMA["properties"]
    assert "exec_refusal" not in SCOUT_SCHEMA["properties"]
    assert "exit_code" not in SCOUT_SCHEMA["required"]


def test_constants():
    assert OP_SIZING_ASSEMBLE_SCOUTED == "sizing.assemble_scouted"
    assert HALT_EXEC_REFUSED == "exec_refused"
    assert ac.HALT_SCOUT_NO_SHELL_CALL == "scout_no_shell_call" != HALT_EXEC_REFUSED
    assert ac.HALT_EXEC_REFUSED is HALT_EXEC_REFUSED
