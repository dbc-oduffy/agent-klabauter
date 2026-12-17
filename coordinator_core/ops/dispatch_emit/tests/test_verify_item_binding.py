"""The ask Verify leg carries and admits only the ledger rows of the verify item it is bound to."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import (
    VERIFY_EMPTY_RETRY_JS,
    VERIFY_ITEM_OUT_OF_BOUND,
    VERIFY_OWED_IDS_JS,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_verify_leg_empty_retry import _script as _composed
from coordinator_core.win_portability import no_console_creationflags

_R1_TEXT = "if you are encountering engine friction, YOU are responsible for it"
_R2_TEXT = "Verify carries only the rows of its bound item"
_BOUND = ["R2"]


def _script(monkeypatch: pytest.MonkeyPatch) -> str:
    """The composed ask script in its readable form; the size-driven minify would rename the helpers the node harness splices."""
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)
    return _composed(monkeypatch)


def _owed_clause(script: str, bound: list, req_text: dict) -> str:
    """Runs the composed OWED ROWS clause of the verify prompt under node, with `bound` as the item's rows."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    start = script.index("(_vOwedIds().length ? ' OWED ROWS")
    end = script.index(": '')", start) + len(": '')")
    source = (
        f"const _vOwedIds = () => {json.dumps(bound)}; const _reqText = {json.dumps(req_text)};\n"
        f"console.log({script[start:end]});\n"
    )
    proc = subprocess.run([node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def _drive(monkeypatch: pytest.MonkeyPatch, verdicts: list, bound: list) -> dict:
    """Runs the composed reply check under node with a stub verify leg answering `verdicts` in order."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    assert VERIFY_EMPTY_RETRY_JS in _script(monkeypatch)
    source = (
        "let _halted = null; let _verify = null; let _calls = 0; const _logs = []; const log = (m) => _logs.push(m);\n"
        "const _runId = 'r1'; const _sizingRel = 'state/sizings/x.yaml'; const _planRel = 'docs/plans/p.md';\n"
        f"const _manifest = {json.dumps({'ledger_item_ids': bound})}; const _gate = {{}}; const _verifyLateIds = []; const _reqText = {{}};\n"
        f"const _verdicts = {json.dumps(verdicts)}; let _vMissing = ''; const _asks = [];\n"
        "const _runVerify = async () => { _calls += 1; _asks.push(_vMissing); "
        "_verify = JSON.parse(JSON.stringify(_verdicts[Math.min(_calls - 1, _verdicts.length - 1)])); return _verify; };\n"
        + VERIFY_OWED_IDS_JS
        + "\n(async () => {\n_verify = await _runVerify();\n"
        + VERIFY_EMPTY_RETRY_JS
        + "\nconsole.log(JSON.stringify({ halted: _halted, calls: _calls, ledger: _verify, asks: _asks }));\n})();\n"
    )
    proc = subprocess.run([node, "-"], input=source, capture_output=True, text=True, timeout=30, **no_console_creationflags())
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_the_verify_prompt_quotes_only_the_bound_item_rows_by_id(monkeypatch: pytest.MonkeyPatch) -> None:
    clause = _owed_clause(_script(monkeypatch), _BOUND, {"R1": _R1_TEXT, "R2": _R2_TEXT})
    assert "R2 = " + json.dumps(_R2_TEXT) in clause
    assert "R1" not in clause and _R1_TEXT not in clause


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_verdict_naming_r1_outside_the_bound_item_is_re_asked_once_then_refused_with_a_typed_halt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reply = {"items": [{"id": "R2", "status": "met"}, {"id": "R1", "status": "met"}]}
    out = _drive(monkeypatch, [reply], _BOUND)
    assert out["calls"] == 2
    assert "R1" in out["asks"][1] and "R2" in out["asks"][1] and "not bound" in out["asks"][1]
    halted = out["halted"]
    assert halted["halted"] == "ledger-check"
    assert halted["out_of_item_ids"] == ["R1"]
    assert halted["bound_ids"] == _BOUND
    assert [(i["id"], i["status"]) for i in halted["items"]] == [("R1", VERIFY_ITEM_OUT_OF_BOUND)]
    assert "R1" in halted["reason"] and VERIFY_ITEM_OUT_OF_BOUND in halted["reason"]
    assert [i["id"] for i in out["ledger"]["items"]] == ["R2"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_re_ask_that_drops_the_out_of_item_row_passes_clean(monkeypatch: pytest.MonkeyPatch) -> None:
    dirty = {"items": [{"id": "R2", "status": "met"}, {"id": "R1", "status": "met"}]}
    clean = {"items": [{"id": "R2", "status": "met"}]}
    out = _drive(monkeypatch, [dirty, clean], _BOUND)
    assert out["calls"] == 2
    assert out["halted"] is None
    assert [i["id"] for i in out["ledger"]["items"]] == ["R2"]


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_reply_holding_exactly_the_bound_rows_is_never_re_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _drive(monkeypatch, [{"items": [{"id": "R2", "status": "met"}]}], _BOUND)
    assert out["calls"] == 1
    assert out["halted"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_no_bound_rows_leaves_the_out_of_item_check_off(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _drive(monkeypatch, [{"items": [{"id": "R1", "status": "met"}]}], [])
    assert out["calls"] == 1
    assert out["halted"] is None


@pytest.mark.spawns_process
@pytest.mark.cadence
def test_a_bound_row_without_recorded_text_is_still_named_in_the_verify_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    clause = _owed_clause(_script(monkeypatch), _BOUND, {})
    assert 'R2 = ""' in clause
