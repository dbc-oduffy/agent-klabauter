"""`dispatch.acceptance_em_receipts` credits an EM-run acceptance receipt recorded after the run's last declared write, and the emitted ledger keeps that row met."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.acceptance_em_receipt import ACCEPTANCE_EM_RECEIPTS_OP, _handler, acceptance_em_receipts
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.plan_tasks_mutate import evidence_sidecar_path
from coordinator_core.win_portability import no_console_creationflags

from coordinator_core.ops.dispatch_emit.acceptance_gate import _EM_DISCHARGE_HINT

_RUN = "run-em-1"
_PLAN = "docs/plans/p.md"
_COMMAND = "python -m pytest pkg/tests/test_x.py -q"
_WRITE_AT = datetime(2026, 12, 11, 22, 0, 0, tzinfo=timezone.utc)
_AFTER = "2026-12-11T22:30:00Z"
_BEFORE = "2026-12-11T21:30:00Z"


def _repo(tmp_path: Path, entries: list, declared: object = ("pkg/mod.py",)) -> Path:
    (tmp_path / ".git").mkdir()
    record = tmp_path / RECORD_DIR_ROOT / _RUN
    record.mkdir(parents=True)
    if declared is not None:
        (record / "manifest.json").write_text(json.dumps({"review_declared_paths": list(declared)}), encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    written = tmp_path / "pkg" / "mod.py"
    written.write_text("x = 1\n", encoding="utf-8")
    os.utime(written, (_WRITE_AT.timestamp(), _WRITE_AT.timestamp()))
    plan = tmp_path / _PLAN
    plan.parent.mkdir(parents=True)
    plan.write_text("# plan\n", encoding="utf-8")
    evidence_sidecar_path(plan).write_text(yaml.safe_dump({"rows": {"C2": entries}}), encoding="utf-8")
    return tmp_path


def _params() -> dict:
    return {"run_id": _RUN, "plan": _PLAN, "rows": [{"row_id": "C2", "command": _COMMAND}]}


def _receipt(at: str, exit_code: int = 0, command: str = _COMMAND) -> dict:
    return {"recorded_at": at, "text": f"acceptance-receipt: exit={exit_code} command={command}"}


def test_a_receipt_recorded_after_the_last_declared_write_credits_the_row(tmp_path) -> None:
    root = _repo(tmp_path, [_receipt(_AFTER)])
    reply = acceptance_em_receipts(_params(), root)
    assert reply["credits"] == {"C2": {"exit": 0, "recorded_at": _AFTER, "command": _COMMAND}}
    assert reply["last_write_at"] == "2026-12-11T22:00:00Z"


def test_the_registered_handler_serves_the_common_dir_it_is_keyed_on(tmp_path) -> None:
    root = _repo(tmp_path, [_receipt(_AFTER)])
    assert ACCEPTANCE_EM_RECEIPTS_OP == "dispatch.acceptance_em_receipts"
    assert _handler(_params(), root / ".git")["credits"]["C2"]["exit"] == 0


@pytest.mark.parametrize(
    "entry",
    [
        _receipt(_BEFORE),
        _receipt(_AFTER, exit_code=1),
        _receipt(_AFTER, command="python -m pytest pkg/tests/test_other.py -q"),
        {"recorded_at": _AFTER, "text": "ran the tests, all green"},
    ],
)
def test_a_stale_red_other_command_or_free_text_receipt_credits_nothing(tmp_path, entry) -> None:
    root = _repo(tmp_path, [entry])
    assert acceptance_em_receipts(_params(), root)["credits"] == {}


@pytest.mark.parametrize("declared", [None, [], ["pkg/gone.py"]])
def test_a_run_with_no_declared_or_existing_writes_credits_nothing(tmp_path, declared) -> None:
    root = _repo(tmp_path, [_receipt(_AFTER)], declared=declared)
    reply = acceptance_em_receipts(_params(), root)
    assert reply == {"credits": {}, "last_write_at": None}


def test_a_plan_path_escaping_the_repo_root_is_refused(tmp_path) -> None:
    root = _repo(tmp_path, [_receipt(_AFTER)])
    reply = acceptance_em_receipts({**_params(), "plan": "../outside.md"}, root)
    assert reply["credits"] == {} and "error" in reply


_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_ROW = {
    "row_id": "C2",
    "register_rows": ["R1"],
    "argv": ["python", "-m", "pytest", "pkg/tests/test_x.py", "-q"],
    "command": _COMMAND,
}


def _compose() -> str:
    mp = pytest.MonkeyPatch()
    try:
        mp.setattr(ask_compose, "_known_arm", lambda *_: "xs")
        mp.setattr(ask_compose, "_acceptance_rows", lambda *_: [_ROW])
        return compose_ask_script(
            repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
            wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
            **REVIEW_KW,
        )
    finally:
        mp.undo()


def _ledger(report: str, engine_op: str) -> dict:
    """Run the composed decls and demotion line with the acceptance leg stubbed to `report` and `engineOp` to `engine_op`."""
    demotion = re.search(r"    if \(_ledger && Array\.isArray\(_ledger\.items\)\) _ledger\.items = _demoteRed\(.*?;\n", _compose())
    assert demotion, "the composed script never feeds acceptance exits to _demoteRed"
    node = shutil.which("node")
    assert node is not None, "node is required: the demotion is JS and a skip would pass the falsifier"
    harness = (
        "const _runId = 'run-1'; const _planRel = 'docs/plans/p.md'; const _USAGE_LIMIT_RE = /nomatch/;\n"
        "const log = () => {};\n"
        f"const _stubLeg = async () => ({report});\n"
        f"{engine_op}\n"
        "let _ledger = { items: [{ id: 'R1', status: 'met' }] };\n"
        f"{ask_compose._acceptance_decls_js([_ROW], '_stubLeg()')}\n"
        "(async () => {\n"
        "  await _runAcceptance();\n"
        f"{demotion.group(0)}"
        "  process.stdout.write(JSON.stringify(_ledger.items[0]));\n"
        "})();\n"
    )
    out = subprocess.run(
        [node, "-"], input=harness, capture_output=True, text=True, timeout=20, check=True, **no_console_creationflags()
    )
    return json.loads(out.stdout)


_CREDIT_OP = (
    "const _asked = []; "
    "const engineOp = async (op, p) => { _asked.push(op); "
    f"return {{ credits: {{ C2: {{ exit: 0, recorded_at: '{_AFTER}', command: {json.dumps(_COMMAND)} }} }} }}; }};"
)


def test_a_credited_receipt_keeps_the_row_met_when_the_leg_reported_no_exit() -> None:
    item = _ledger("{ results: [{ row_id: 'C2' }] }", _CREDIT_OP)
    assert item["status"] == "met"
    assert "remaining" not in item


def test_no_credit_leaves_the_row_demoted_as_unreported() -> None:
    item = _ledger("{ results: [{ row_id: 'C2' }] }", "const engineOp = async () => ({ credits: {} });")
    assert item["status"] == "not_met"
    assert item["remaining"] == [f"acceptance exit unreported: {_COMMAND}{_EM_DISCHARGE_HINT}"]


@pytest.mark.parametrize(
    "engine_op",
    ["", "const engineOp = async () => { throw new Error('op down'); };", "const engineOp = async () => null;"],
)
def test_a_missing_or_failing_engine_op_credits_nothing(engine_op: str) -> None:
    item = _ledger("{ results: [{ row_id: 'C2' }] }", engine_op)
    assert item["status"] == "not_met"
    assert item["remaining"] == [f"acceptance exit unreported: {_COMMAND}{_EM_DISCHARGE_HINT}"]


def test_a_reported_red_exit_is_never_overridden_by_a_receipt() -> None:
    item = _ledger("{ results: [{ row_id: 'C2', exit: 1 }] }", _CREDIT_OP)
    assert item["status"] == "not_met"
    assert item["remaining"] == [f"acceptance exit 1: {_COMMAND}"]
