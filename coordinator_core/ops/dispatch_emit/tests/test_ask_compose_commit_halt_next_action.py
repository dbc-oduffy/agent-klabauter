"""A commit-stage refusal with nothing left to revise keeps the terminal_commit next_action."""

from __future__ import annotations

import json
import shutil
import subprocess
from unittest import mock

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, halt_refire
from coordinator_core.ops.dispatch_emit.land_run_contract import OP_NAME
from coordinator_core.ops.dispatch_emit.tests.conftest import shared_decls
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose import _compose
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_ELSE_PREFIX = "    else { if (!_halted) _halted = { halted: 'commit'"
_RESUME_PREFIX = "  if (_resumeLedger && _nextAction && _nextAction.params && _gate.resume_ledger.inline_review"

_HARNESS = """
let _halted = null, _reviseAndRefire = 'unset', _planRel = 'p.md', _sizingRel = 's.yaml', _runId = 'r';
let _incompleteChunks = %s, _commit = %s, _resumeLedger = %s, _gate = %s;
let _nextAction = %s;
const _mkRevise = () => ({ reason: 'x' });
const _commitLedgerDetail = () => '';
%s
if (false) {}
%s
console.log(JSON.stringify({ halted: _halted, revise: _reviseAndRefire, na: _nextAction }));
"""

_IR = {"integration_stem": "stem", "slices": 1, "fixes": 1}


def _script() -> str:
    # This module is outside conftest's literal-text list, so lift the minify ceiling here to read the formatted script.
    with mock.patch.object(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9):
        return _compose(in_run_commit=True, script_path="x.mjs")


def _line(prefix: str) -> str:
    lines = [ln for ln in _script().split("\n") if ln.lstrip().startswith(prefix.lstrip())]
    assert len(lines) == 1
    return lines[0]


def _drive(js_line: str, *, incomplete=(), commit=None, resume=False, gate=None, na=None) -> dict:
    na = na if na is not None else {"kind": "terminal_commit", "op": OP_NAME,"params": {"inline_review": _IR}}
    program = _HARNESS % (
        json.dumps(list(incomplete)), json.dumps(commit or {"refused": "since-base-overlap"}),
        json.dumps(resume), json.dumps(gate or {}), json.dumps(na), shared_decls(_script()), js_line,
    )
    out = subprocess.run(
        ["node", "-"], input=program, capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout
    return json.loads(out)


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_refusal_with_no_incomplete_chunk_keeps_terminal_commit_and_review():
    got = _drive(_line(_ELSE_PREFIX))
    assert got["na"]["kind"] == "terminal_commit"
    assert got["na"]["params"]["inline_review"] == _IR
    assert got["revise"] == "unset" or got["revise"] is None
    assert got["na"]["params"]["halted"] == got["halted"]
    assert got["halted"]["halted"] == "commit"
    assert got["halted"]["plan"] == "p.md" and got["halted"]["sizing"] == "s.yaml"


def test_futile_ledger_unmet_refusal_is_closed_in_run_as_already_landed():
    script = _script()
    start = script.index("_commit.refused === 'ledger-unmet' && _commit.refire_futile === true) {")
    block = script[start:script.index("'ledger-row-judgeable'", start)]
    assert "dispatch.record_halted_run_landed" in block and "in_run" in block
    assert "_commit = { committed: true, sha: _futileSha, already_landed: true" in block


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_futile_refusal_the_close_did_not_discharge_halts_without_a_refire_exit():
    got = _drive(_line(_ELSE_PREFIX), commit={"refused": "ledger-unmet", "refire_futile": True})
    assert got["halted"]["halted"] == "commit" and "next_action" not in got["halted"]
    assert got["na"]["kind"] == "terminal_commit" and got["na"]["params"]["halted"] == got["halted"]


_FINALISE = """
let _halted = null, _reviseAndRefire = 'unset', _planRel = 'p.md', _sizingRel = 's.yaml', _runId = 'r';
let _incompleteChunks = [], _commit = %s, _nextAction = %s;
const _mkRevise = () => ({ reason: 'x' });
const _commitLedgerDetail = () => '';
%s
%s
if (false) {}
%s
_refireNextAction();
console.log(JSON.stringify({ halted: _halted }));
"""


def _finalised(commit: dict) -> dict:
    program = _FINALISE % (
        json.dumps(commit),
        json.dumps({"kind": "terminal_commit", "op": OP_NAME, "params": {"inline_review": _IR}}),
        shared_decls(_script()), ask_compose._refire_next_action_helper_js("s.yaml"), _line(_ELSE_PREFIX),
    )
    out = subprocess.run(
        ["node", "-"], input=program, capture_output=True, text=True, check=True, **no_console_creationflags()
    ).stdout
    return json.loads(out)["halted"]


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_a_plain_refusal_still_refires_through_the_refire_envelope():
    plain = _finalised({"refused": "ledger-unmet", "refire_futile": None})["next_action"]
    assert halt_refire.is_refire_next_action(plain)


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_non_futile_ledger_unmet_refusal_leaves_next_action_unset():
    got = _drive(_line(_ELSE_PREFIX), commit={"refused": "ledger-unmet", "refire_futile": None})
    assert "next_action" not in got["halted"]


def test_commit_schema_carries_refire_futile():
    from coordinator_core.ops.dispatch_emit.ask_compose import _COMMIT_SCHEMA

    assert _COMMIT_SCHEMA["properties"]["refire_futile"] == {"type": ["boolean", "null"]}


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_refusal_with_an_incomplete_chunk_still_revises():
    got = _drive(_line(_ELSE_PREFIX), incomplete=["C1"])
    assert got["na"]["kind"] == "revise_and_refire"
    assert got["revise"] == {"reason": "x"}


def test_halt_record_params_carry_run_outcome():
    script = _script()
    assert "run_outcome: { inline_review: _nextAction.params.inline_review" in script
    assert "_nextAction.kind === 'terminal_commit'" in script


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_resume_ledger_inline_review_replaces_the_empty_review():
    recorded = {**_IR, "resumed_run_id": "old-run"}
    got = _drive(
        _line(_RESUME_PREFIX), resume=True, gate={"resume_ledger": {"inline_review": recorded}},
        na={"kind": "terminal_commit", "op": OP_NAME,"params": {"inline_review": {}}},
    )
    assert got["na"]["params"]["inline_review"] == recorded


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_resume_ledger_review_without_stem_takes_the_current_waves_stem_and_slices():
    recorded = {"tests": ["t"], "criterion": "c", "reverify": True}
    got = _drive(
        _line(_RESUME_PREFIX), resume=True, gate={"resume_ledger": {"inline_review": recorded}},
        na={"kind": "terminal_commit", "op": OP_NAME, "params": {"inline_review": _IR}},
    )
    assert got["na"]["params"]["inline_review"] == {**recorded, "integration_stem": "stem", "slices": 1}


@pytest.mark.skipif(shutil.which("node") is None, reason="node absent")
@pytest.mark.spawns_process
def test_no_recorded_review_leaves_the_computed_one():
    got = _drive(_line(_RESUME_PREFIX), resume=True, gate={"resume_ledger": {}})
    assert got["na"]["params"]["inline_review"] == _IR
