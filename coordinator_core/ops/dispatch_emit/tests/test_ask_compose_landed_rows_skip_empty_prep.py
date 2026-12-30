"""A resume whose blocking rows are landed at a sha (closure_recovery rows) skips the empty review prep."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops._workflow_contract import Severity, run_checks
from coordinator_core.ops.dispatch_emit import ask_gate
from coordinator_core.ops.dispatch_emit.ask_compose import RESUME_LEDGER_LANDED_ROWS_FIELD, compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.review_mint.execute_review import NO_SLICES_HALT
from coordinator_core.win_portability import no_console_creationflags


@pytest.fixture(autouse=True)
def _literal_script_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The composed script is asserted as formatted text, so the overflow minifier and the runner cap are lifted."""
    from coordinator_core.ops.dispatch_emit import ask_compose, emit

    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_GUARD_OPEN = "  if (!_halted && (!_reviewPrep ||"
_SHA = "818bc8a55f"
_EMPTY_PREP = {"verdict": "none", "product_files": 0, "slices": [], "basis": "abc"}
_node = pytest.mark.skipif(shutil.which("node") is None, reason="node unavailable")


def _script() -> str:
    return compose_ask_script(
        repo_root="REPO", prompt="do it", sizing_rel=None, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", **REVIEW_KW,
    )


def _fn(script: str, head: str) -> str:
    start = script.index(head)
    return script[start : script.index("\n  }\n", start) + 4]


def _guard(script: str) -> str:
    start = script.index(_GUARD_OPEN)
    return script[start : script.index("\n", start)]


def test_composed_script_reads_the_landed_rows_field_and_stays_valid() -> None:
    script = _script()
    assert f"?.{RESUME_LEDGER_LANDED_ROWS_FIELD} ??" in script
    assert [f for f in run_checks(script) if f.severity is Severity.ERROR] == []


def _run(*, blocking, landed_rows, met_by=None, prep=_EMPTY_PREP, chain_differs=False) -> dict:
    script = _script()
    ledger = {
        "blocking": blocking, RESUME_LEDGER_LANDED_ROWS_FIELD: landed_rows,
        "landed_met_by": met_by or {}, ask_gate.CHAIN_KEPT_DIFFERS_KEY: chain_differs,
    }
    harness = (
        "let _halted = null; let _alreadyDelivered = null; let _alreadyDeliveredRefusal = ''; let _metBySkipped = null; const _logs = [];\n"
        "const log = (m) => { _logs.push(m); };\n"
        f"const _reviewPrep = {json.dumps(prep)}; const _verifyOnly = false; const _runId = 'run-1';\n"
        f"const _gate = {{ resume_ledger: {json.dumps(ledger)} }};\n"
        "const _deliveryNotes = ''; const agent = async () => { throw new Error('no spawn expected'); };\n"
        f"{_fn(script, '  function _metBySinceHaltSkip() {')}\n"
        f"{_fn(script, '  async function _alreadyDeliveredClose() {')}\n"
        "(async () => {\n"
        f"{_guard(script)}\n"
        "process.stdout.write(JSON.stringify({ halted: _halted, delivered: _alreadyDelivered, skipped: _metBySkipped, logs: _logs, gate: _gate }));\n"
        "})();\n"
    )
    out = subprocess.run(
        ["node", "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


@pytest.mark.spawns_process
@_node
def test_landed_rows_with_an_empty_prep_skip_the_halt_and_name_the_sha() -> None:
    result = _run(blocking=["C1"], landed_rows={"C1": _SHA})
    assert result["halted"] is None
    assert result["delivered"] is None
    assert result["skipped"]["shas"] == [_SHA]
    assert _SHA in result["logs"][0]
    assert result["gate"]["resume_ledger"]["landed_met_by"] == {}


@pytest.mark.spawns_process
@_node
@pytest.mark.parametrize(
    ("blocking", "landed_rows", "prep", "chain_differs"),
    [
        (["C1", "C2"], {"C1": _SHA}, _EMPTY_PREP, False),
        (["C1"], {}, _EMPTY_PREP, False),
        (["C1"], {"C1": ""}, _EMPTY_PREP, False),
        (["C1"], {"C1": _SHA}, {**_EMPTY_PREP, "product_files": 2}, False),
        (["C1"], {"C1": _SHA}, {**_EMPTY_PREP, "error": "prep refused"}, False),
        (["C1"], {"C1": _SHA}, _EMPTY_PREP, True),
    ],
)
def test_unlanded_or_unclean_prep_still_halts_on_no_slices(blocking, landed_rows, prep, chain_differs) -> None:
    result = _run(blocking=blocking, landed_rows=landed_rows, prep=prep, chain_differs=chain_differs)
    assert result["skipped"] is None
    assert result["halted"]["halted"].startswith(NO_SLICES_HALT)


@pytest.mark.spawns_process
@_node
@pytest.mark.parametrize("prep", [None, {"product_files": None, "slices": None}])
def test_absent_or_incomplete_prep_with_landed_rows_and_kept_at_head_skips_the_halt(prep) -> None:
    result = _run(blocking=["C1"], landed_rows={"C1": _SHA}, prep=prep)
    assert result["halted"] is None
    assert result["skipped"]["shas"] == [_SHA]


@pytest.mark.spawns_process
@_node
def test_absent_prep_with_kept_differing_from_head_still_halts() -> None:
    result = _run(blocking=["C1"], landed_rows={"C1": _SHA}, prep=None, chain_differs=True)
    assert result["skipped"] is None
    assert result["halted"]["halted"].startswith(NO_SLICES_HALT)
