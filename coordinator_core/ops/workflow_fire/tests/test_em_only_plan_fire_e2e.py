"""A plan whose only open row is EM-owned: the real gate and stage output, driven through the headless fire, hands over with exit 0."""
from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL
from coordinator_core.ops.dispatch_emit.tests.test_em_owed_handover import _EM, _halt, _stage
from coordinator_core.ops.workflow_fire import headless, notify
from coordinator_core.ops.workflow_fire.tests.test_headless import record

RUN = 'run-20260101T000000-aaaaaa'


def _fire(repo, halted_by: dict) -> dict:  # noqa: F811
    return headless.execute(record(repo, 'return ' + json.dumps({'run_id': RUN, 'halted_by': halted_by}) + ';'))


def _assert_handed_over(result: dict) -> None:
    assert result['outcome'] == 'handed_over'
    assert result['exit_code'] == 0
    basis = result['outcome_basis']
    assert 'E1' in basis and PLAN_REL in basis and 'em-discharge' in basis
    assert 'halted_runs' not in result and 'halt_error' not in result and 'unlanded_halt' not in result
    text = notify._text({'state': 'exited', 'exit_code': 0, 'outcome': result['outcome'], 'fire_id': 'f', 'run_id': RUN,
                         'repo_root': '.', 'executor': 'headless', 'outcome_basis': basis})
    assert 'E1' in text and 'Workflow failed' not in text


def test_the_gate_halt_of_an_em_only_plan_hands_over(repo):  # noqa: F811
    halt = _halt(repo, [('E1', 'open', _EM)])
    _assert_handed_over(_fire(repo, halt))


def test_the_stage_refusal_of_an_em_only_plan_hands_over(repo):  # noqa: F811
    reply = _stage(repo, [('E1', 'open', _EM)])
    halted = {'halted': 'refusal', 'kind': 'refusal', 'reason': reply['error'], 'plan': PLAN_REL, 'em_owed': reply['em_owed']}
    _assert_handed_over(_fire(repo, halted))


def test_an_externally_gated_row_beside_e1_still_fails(repo):  # noqa: F811
    from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_nothing_executable_prefire import _GATED

    halt = _halt(repo, [('E1', 'open', _EM), ('G1', 'open', _GATED)])
    assert 'em_owed' not in halt
    result = _fire(repo, halt)
    assert result['outcome'] in ('failed', 'halted')
    assert result['exit_code'] != 0
