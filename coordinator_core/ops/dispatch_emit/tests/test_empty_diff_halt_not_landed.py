"""An empty-diff halt with no at-HEAD proof counts its declared-write rows incomplete and routes to a refire, never exit/landed."""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import halt_refire as hr
from coordinator_core.ops.dispatch_emit.ask_compose import _UNWRITTEN_ROWS_INCOMPLETE_JS
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_met_by_resume_skips_empty_prep import (
    _EMPTY_PREP,
    _fn,
    _guard,
    _script,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import needed_decls
from coordinator_core.ops.review_mint.execute_review import NO_SLICES_HALT
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence, pytest.mark.usefixtures("readable_bodies")]

_node = pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")

_ROW = {"id": "C1", "agent_type": "coordinator:executor", "writes": ["coordinator_core/ops/x.py"]}
_DECLINE = "C1: I will not make this change; the brief names a file I cannot write."
_DONE_NO_WRITE = "C1: DONE: the change is in place."
_LANDED_SHA = "348c80115d"


def _replay(*, notes: str, rows: list, prep: dict, close_reply: dict | None = None) -> dict:
    script = _script()
    assert _UNWRITTEN_ROWS_INCOMPLETE_JS in script
    refire = hr.refire_next_action_js("'CALL'", "_halted.next_action", "_halted.halted", "'why'")
    close_fn = _fn(script, "  async function _alreadyDeliveredClose() {")
    hoisted = "".join(f"var {name} = '';\n" for name in sorted(set(re.findall(r"\b_BB\d+\b", close_fn))))
    harness = hoisted + (
        "const _agentDefsClause = () => ''; const _agentHead = () => ''; const _agentRead = () => ''; let _halted = null; "
        "let _alreadyDelivered = null; let _alreadyDeliveredRefusal = ''; let _metBySkipped = null; const _logs = [];\n"
        "const log = (m) => { _logs.push(m); };\n"
        f"const _reviewPrep = {json.dumps(prep)}; const _verifyOnly = false; const _runId = 'run-1'; const _sizingRel = 's';\n"
        f"const _gate = {{ resume_ledger: null }}; const _manifest = {{ rows: {json.dumps(rows)} }};\n"
        "const _incompleteChunks = []; const _notStarted = []; const _chunkReason = {};\n"
        f"const _deliveryNotes = {json.dumps(notes)}; let _agentCalls = 0;\n"
        f"const agent = async () => {{ _agentCalls++; return {json.dumps(close_reply)}; }};\n"
        f"{_fn(script, '  function _metBySinceHaltSkip() {')}\n"
        f"{_fn(script, '  async function _alreadyDeliveredClose() {')}\n"
        f"{refire}\n"
        "(async () => {\n"
        f"{_guard(script)}\n"
        f"{_UNWRITTEN_ROWS_INCOMPLETE_JS}\n"
        "if (_halted && typeof _halted === 'object') { _halted.next_action = 'legacy'; _refireNextAction(); }\n"
        "process.stdout.write(JSON.stringify({ halted: _halted, delivered: _alreadyDelivered, incomplete: _incompleteChunks, "
        "reason: _chunkReason, calls: _agentCalls }));\n"
        "})();\n"
    )
    harness = needed_decls(script, harness) + "\n" + harness
    out = subprocess.run(
        ["node", "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


@_node
@pytest.mark.parametrize("notes", [_DECLINE, _DONE_NO_WRITE])
def test_incident_replay_unwritten_row_is_incomplete_and_the_halt_refires(notes: str) -> None:
    result = _replay(notes=notes, rows=[_ROW], prep=_EMPTY_PREP)
    assert result["halted"]["halted"].startswith(NO_SLICES_HALT)
    assert result["incomplete"] == ["C1"] and "wrote no declared path" in result["reason"]["C1"]
    na = result["halted"]["next_action"]
    assert na["kind"] == hr.REFIRE_KIND and not hr.is_exit_next_action(na)
    assert result["calls"] == 0


@_node
def test_a_run_with_a_written_path_keeps_its_grading() -> None:
    prep = {"verdict": "partition-ok", "product_files": 1, "slices": [{"id": "s1", "files": ["coordinator_core/ops/x.py"]}]}
    result = _replay(notes=_DONE_NO_WRITE, rows=[_ROW], prep=prep)
    assert result["halted"] is None and result["incomplete"] == []


@_node
def test_a_row_declaring_no_writes_keeps_its_grading() -> None:
    result = _replay(notes="V1: DONE: checked.", rows=[{"id": "V1", "agent_type": "coordinator:executor", "writes": []}], prep=_EMPTY_PREP)
    assert result["halted"]["next_action"]["kind"] == hr.REFIRE_KIND
    assert result["incomplete"] == []


@_node
def test_work_proved_at_head_closes_in_run_and_counts_nothing_incomplete() -> None:
    notes = f"C1: DONE (already delivered at HEAD by commit {_LANDED_SHA})"
    result = _replay(notes=notes, rows=[_ROW], prep=_EMPTY_PREP, close_reply={"ok": True, "sha": _LANDED_SHA, "close": None})
    assert result["halted"] is None and result["delivered"]["sha"] == _LANDED_SHA
    assert result["incomplete"] == [] and result["calls"] == 1


@_node
def test_a_refused_at_head_claim_still_counts_the_row_incomplete() -> None:
    notes = f"C1: DONE (already delivered at HEAD by commit {_LANDED_SHA})"
    result = _replay(notes=notes, rows=[_ROW], prep=_EMPTY_PREP, close_reply={"ok": False, "error": "write set is not clean at HEAD"})
    assert result["halted"]["next_action"]["kind"] == hr.REFIRE_KIND
    assert result["incomplete"] == ["C1"]
