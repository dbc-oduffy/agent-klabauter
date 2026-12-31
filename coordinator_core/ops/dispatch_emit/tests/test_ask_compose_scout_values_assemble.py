"""ask_compose: a scout reply carrying a full sizing but no sizing-assemble result is assembled via the size-retry leg."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import (
    SCOUT_DID_NOT_ASSEMBLE_REASON,
    SCOUT_DID_NOT_ASSEMBLE_RETRY,
    compose_ask_script,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, needed_decls
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_engine_assemble import _prelude
from pathlib import Path

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_SPAN_START = "  const _q = "
_SPAN_END = "  let _gate = "

_FULL = {
    "tshirt": "M",
    "intent": "add a thing",
    "name": "my-thing",
    "premise_provenance": "ask",
    "premise_evidence": "the ask text",
    "exit_criterion": "EXITCRIT-QUOTED-MARKER passes",
    "writes": ["a/b.py"],
}
_DECISION = json.dumps({"route": "plan"}, indent=2)
_RETRY_OK = {"exit_code": 0, "stdout": _DECISION, "stderr": "", "arm": "M", "halt": None}
_RETRY_NO_PROOF = {"exit_code": 0, "stdout": "not run", "stderr": ""}


def _stub_wrap(text):
    return "  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]


def _compose(**over) -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="add a thing", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=_stub_wrap, plan_blitz_text="stub", **REVIEW_KW, **over,
    )


def _span(script: str) -> str:
    """From the scout call's helpers through the gate-reply assignment."""
    start = script.index(_SPAN_START)
    gate = script.index(_SPAN_END)
    return script[start : script.index("\n", gate)]


def _drive(first: dict, replies: list[dict], tmp_path) -> dict:
    if not shutil.which("node"):
        pytest.skip("node not installed")
    script = _compose()
    head = (
        "let _halted = null, _writes = [], _gated = [], _sizingRel = null;\n"
        "const _runId = 'run-1', REPO_ROOT = '/r', _SESSION_ID = null, _crossRepoApproved = false;\n"
        "const _agentDefsClause = () => ''; const _agentHead = () => ''; const _agentRead = () => ''; const _briefPrecedenceTail = '';\n"
        "const phase = () => {};\n"
        + _prelude(script)
        + "\nlet _ragBlock = '';\n"
        f"const _replies = {json.dumps([first, *replies])};\n"
        "const _calls = [];\n"
        "const agent = async (p, o) => { _calls.push({ prompt: String(p), label: o.label }); return _replies.shift(); };\n"
    )
    span = _span(script)
    prog = (
        head
        + needed_decls(script, span, head) + "\n"
        "(async () => {\n"
        + span
        + "\nconsole.log(JSON.stringify({ halted: _halted, gate: _gate, calls: _calls, "
        "sizingPath: _sizingPath }));\n"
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


@pytest.mark.parametrize("exit_fields", [{"exit_code": 0, "stdout": "not run", "stderr": ""}, {}], ids=["exit0-not-run", "no-exit-code"])
def test_a_values_only_first_reply_assembles_via_one_retry_and_reaches_the_gate(exit_fields, tmp_path: Path) -> None:
    out = _drive({**_FULL, **exit_fields}, [_RETRY_OK], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-retry"]
    retry = out["calls"][1]["prompt"]
    assert "--tshirt 'M'" in retry
    assert _FULL["exit_criterion"] in retry
    assert "--write " in retry and out["sizingPath"] in retry
    assert SCOUT_DID_NOT_ASSEMBLE_RETRY not in retry
    assert out["halted"] is None
    assert out["gate"]["arm"] == "M"


def test_a_first_reply_missing_a_required_field_gets_the_no_values_retry(tmp_path: Path) -> None:
    first = {k: v for k, v in _FULL.items() if k != "premise_evidence"}
    out = _drive({**first, "exit_code": 0, "stdout": "not run", "stderr": ""}, [_RETRY_OK], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-retry"]
    retry = out["calls"][1]["prompt"]
    assert SCOUT_DID_NOT_ASSEMBLE_RETRY in retry
    assert "--tshirt 'M'" not in retry


def test_a_retry_that_also_proves_nothing_halts_with_a_named_refusal(tmp_path: Path) -> None:
    out = _drive({**_FULL, "exit_code": 0, "stdout": "not run", "stderr": ""}, [_RETRY_NO_PROOF], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size", "size-retry"]
    assert out["halted"]["halted"] == "refusal"
    reason = out["halted"]["reason"]
    assert "sizing-assemble did not run" in reason or SCOUT_DID_NOT_ASSEMBLE_REASON in reason


def test_a_retry_that_proves_nothing_but_reports_the_sizing_file_present_does_not_halt(tmp_path: Path) -> None:
    out = _drive(
        {**_FULL, "exit_code": 0, "stdout": "not run", "stderr": ""},
        [{**_RETRY_NO_PROOF, "sizing_present": True}], tmp_path,
    )
    assert [c["label"] for c in out["calls"]] == ["size", "size-retry"]
    assert out["halted"] is None


def test_a_non_zero_exit_with_values_fires_no_retry(tmp_path: Path) -> None:
    first = {**_FULL, "exit_code": 2, "stdout": "boom", "stderr": "bad"}
    out = _drive(first, [], tmp_path)
    assert [c["label"] for c in out["calls"]] == ["size"]
    assert "sizing-assemble failed (exit 2)" in out["halted"]["reason"]


def test_staged_scout_body_moves_to_the_sink_and_the_retry_keeps_its_dynamic_command() -> None:
    sink: dict[str, str] = {}
    staged = _compose(staged_out=sink)
    inline = _compose()
    body = "a question answered, a survey, a comparison"
    assert body in inline and body not in staged
    assert any(body in text for text in sink.values())
    for label in ("size", "size-retry"):
        end = staged.index(f"label: '{label}'")
        call = staged[staged.rindex("await ", 0, end) : end]
        assert "_readStagedPrompt('p-" in call, label
    assert any("sizing-assemble" in text for text in sink.values())
    assert "--tshirt " in staged and "_scoutHasValues(_scoutedFirst)" in staged


def test_the_size_retry_call_site_stays_single() -> None:
    assert _compose().count("label: 'size-retry'") == 1
