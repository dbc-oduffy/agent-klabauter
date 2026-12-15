"""An incomplete prep reply closes in-run through the op with no executor claim; any other prep shape still halts."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.review_mint.execute_review import NO_SLICES_HALT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_GUARD_OPEN = "  if (!_halted && (!_reviewPrep ||"
_LANDED = "348c80115d"
_BB_DECL = re.compile(r"^const _BB\d+ = `(?:[^`\\]|\\.)*`;\n", re.M | re.S)


def _script() -> str:
    return compose_ask_script(
        repo_root="REPO",
        prompt="do it",
        sizing_rel=None,
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]),
        plan_blitz_text="stub",
        **REVIEW_KW,
    )


def _hook(script: str) -> str:
    start = script.index("  async function _alreadyDeliveredClose() {")
    return script[start : script.index("\n  }\n", start) + 4]


def _guard(script: str) -> str:
    start = script.index(_GUARD_OPEN)
    return script[start : script.index("\n", start)]


def _run(prep: object, reply: object, notes: str = "r1: DONE (changed x.py)") -> dict:
    script = _script()
    assert "let _alreadyDeliveredPrep = null;" in script
    harness = (
        "const _agentDefsClause = () => ''; const _agentHead = () => ''; const _agentRead = () => ''; const _briefPrecedenceTail = ''; "
        "let _halted = null; let _alreadyDelivered = null; let _alreadyDeliveredRefusal = ''; let _alreadyDeliveredPrep = null;\n"
        f"const _reviewPrep = {json.dumps(prep)}; const _verifyOnly = false; const _runId = 'run-1';\n"
        f"const _deliveryNotes = {json.dumps(notes)}; let _agentCalls = []; let _agentReply = {json.dumps(reply)};\n"
        "const agent = async (p, o) => { _agentCalls.push(p); return _agentReply; };\n"
        f"{''.join(_BB_DECL.findall(script))}{_hook(script)}\n"
        "(async () => {\n"
        f"{_guard(script)}\n"
        "process.stdout.write(JSON.stringify({ halted: _halted, delivered: _alreadyDelivered, calls: _agentCalls }));\n"
        "})();\n"
    )
    out = subprocess.run(
        ["node", "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


_node = pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")


@_node
@pytest.mark.parametrize("prep", [{}, {"slices": [], "product_files": 0}, {"slices": []}])
def test_incomplete_prep_without_an_at_head_note_closes_with_the_op_sha(prep) -> None:
    result = _run(prep, {"ok": True, "sha": _LANDED, "close": {"queued": False}})
    assert result["halted"] is None
    assert result["delivered"]["sha"] == _LANDED
    assert len(result["calls"]) == 1 and '"in_run":true' in result["calls"][0]


@_node
def test_op_refusal_on_an_incomplete_prep_halts_with_the_reason() -> None:
    result = _run({}, {"ok": False, "error": "write set not clean since head_sha"})
    assert result["halted"]["halted"].startswith(NO_SLICES_HALT)
    assert "Already-delivered claim refused: write set not clean" in result["halted"]["reason"]
    assert result["delivered"] is None
    assert len(result["calls"]) == 1


@_node
@pytest.mark.parametrize(
    "prep",
    [
        {"product_files": 2},
        {"slices": [{"id": "s1", "files": ["a.py"]}]},
        {"foreign_claims": [{"path": "a.py"}]},
        {"verdict": "PARTITION-MANDATORY"},
        {"error": "boom"},
        {"review_skip": {"kind": "empty-diff"}},
    ],
)
def test_a_prep_reporting_product_claims_or_a_verdict_never_triggers_the_close(prep) -> None:
    result = _run(prep, {"ok": True, "sha": _LANDED})
    assert result["calls"] == []
    assert result["delivered"] is None
    if result["halted"] is not None:
        assert result["halted"]["halted"].startswith(NO_SLICES_HALT)
