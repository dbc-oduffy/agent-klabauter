"""A headless halt the run chose carries its own outcome; a fault stays failed."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import headless, intended_stop, notify, session_runs
from coordinator_core.ops.workflow_fire.run_feed import run_view
from coordinator_core.ops.workflow_fire.tests.test_headless import record

RUN = 'run-20260101T000000-aaaaaa'
FIRE = "coordinator-invoke dispatch.minted_run fire '{\"sizing\":\"s.yaml\"}'"
EM_OWED = {'plan': 'docs/plans/p.md', 'waiting': ['C1'],
           'rows': [{'id': 'E1', 'detail': 'protected AGENTS.md',
                     'discharge': "coordinator-invoke plan.tasks.mutate '{\"verb\":\"em-discharge\"}'"}]}
CASES = [
    ('handed_over', {'run_id': RUN, 'halted_by': {'halted': 'research', 'kind': 'research', 'route': 'research',
                                                  'reason': "research sizing s.yaml: the run's `fire` entry is the one call",
                                                  'fire': [FIRE]}}),
    ('parked', {'run_id': RUN, 'halted_by': {'halted': 'parked', 'reason': 'parked after plan: stop_after=plan'}}),
    ('parked', {'run_id': RUN, 'halted_by': {'halted': 'parked', 'reason': 'parked: stage-wait: x', 'waits_on': ['r1']}}),
    ('waiting_for_answer', {'run_id': RUN, 'halted_by': {'halted': 'needs_context', 'reason': 'which repo?'}}),
    ('waiting_for_answer', {'run_id': RUN, 'halted_by': {'halted': 'refusal', 'belt_commissions_open': True,
                                                         'reason': 'research belt commissions still need answers'}}),
    ('handed_over', {'run_id': RUN, 'delivery_pending': [{'recipient': 'machine-a', 'msg_id': 'held-m1'}]}),
    ('handed_over', {'run_id': RUN, 'halted_by': {'halted': 'nothing-executable', 'kind': 'nothing-executable',
                                                  'reason': 'no executable rows', 'em_owed': EM_OWED}}),
]
PENDING = {'run_id': RUN, 'delivery_pending': [{'recipient': 'machine-a', 'msg_id': 'held-m1'}]}
FAULTS = [
    {'run_id': RUN, 'halted_by': {'halted': 'nothing-executable', 'kind': 'nothing-executable', 'reason': 'no executable rows'}},
    {'run_id': RUN, 'halted_by': {'halted': 'nothing-executable', 'em_owed': {'plan': 'p.md', 'rows': [{'id': 'E1'}]}}},
    {'run_id': RUN, 'halted_by': {'halted': 'nothing-executable', 'em_owed': {'plan': 'p.md', 'rows': []}}},
    {'run_id': RUN, 'halted_by': {'halted': 'nothing-executable', 'em_owed': 'E1'}},
    {'run_id': RUN, 'parent_id': 'p', 'halted_by': {'halted': 'nothing-executable', 'em_owed': EM_OWED},
     'runs': [{'run_id': 'r2', 'halted_by': {'halted': 'refusal', 'reason': 'stage refused'}}]},
    {'run_id': RUN, 'halted_by': {'halted': 'nothing-executable', 'em_owed': EM_OWED},
     'launchers': [{'run_id': 'r2', 'status': 'ok', 'result': {'halted_by': {'halted': 'refusal'}}}]},
    {'run_id': RUN, 'halted_by': {'halted': 'refusal', 'reason': 'stage refused: research belt commissions still need answers'}},
    {'run_id': RUN, 'halted_by': {'halted': 'research', 'reason': 'no route'}},
    {'run_id': RUN, 'halted_by': {'leg': 'research-close', 'halted': 'close_refused', 'evidence_reason': 'missing_output'}},
    {'run_id': RUN, 'halted_by': {'leg': 'research-close', 'halted': 'close_refused', 'evidence_reason': 'verdict_absent'}},
    {'run_id': RUN, 'closed': {'committed': False, 'exit_code': 1}},
]


def _run(tmp_path: Path, value) -> dict:
    return headless.execute(record(tmp_path, 'return ' + json.dumps(value) + ';'))


@pytest.mark.parametrize('outcome, value', CASES)
def test_an_intended_stop_has_its_own_outcome_and_exit_zero(tmp_path, outcome, value):
    result = _run(tmp_path, value)
    assert result['outcome'] == outcome
    assert result['exit_code'] == 0
    assert result['outcome_basis'] and 'executor error' not in result['outcome_basis']


@pytest.mark.parametrize('value', FAULTS)
def test_a_fault_halt_stays_failed_or_halted(tmp_path, value):
    result = _run(tmp_path, value)
    assert result['outcome'] in ('failed', 'halted')
    assert result['exit_code'] != 0


def test_the_em_owed_reason_names_row_plan_command_and_waiting_rows():
    _, reason, kind = intended_stop.classify(CASES[-1][1])
    assert kind == 'nothing-executable'
    assert 'E1 (protected AGENTS.md)' in reason and 'docs/plans/p.md' in reason and 'em-discharge' in reason
    assert 'C1' in reason


def test_a_fan_whose_children_all_carry_em_owed_still_hands_over():
    value = {'run_id': RUN, 'parent_id': 'p', 'halted_by': {'halted': 'refusal', 'em_owed': EM_OWED},
             'runs': [{'run_id': 'r2', 'halted_by': {'halted': 'refusal', 'em_owed': EM_OWED}}]}
    assert intended_stop.classify(value)[0] == 'handed_over'


def test_the_handover_basis_names_the_next_call(tmp_path):
    assert FIRE in _run(tmp_path, CASES[0][1])['outcome_basis']


@pytest.mark.parametrize('outcome', intended_stop.INTENDED_STOP_OUTCOMES)
def test_readers_see_the_stop_not_a_failure_and_never_clean(outcome):
    rec = {'state': 'exited', 'exit_code': 0, 'outcome': outcome, 'fire_id': 'f', 'run_id': RUN, 'repo_root': '.',
           'executor': 'headless', 'outcome_basis': 'why'}
    assert session_runs.fire_outcome(rec) == outcome
    text = notify._text(rec)
    assert 'Workflow failed' not in text and 'Workflow completed' not in text
    assert 'why' in text


def test_an_unknown_outcome_still_reads_unknown_to_the_projection():
    rec = {'state': 'exited', 'exit_code': 0, 'outcome': 'something-new'}
    assert session_runs.fire_outcome(rec) == 'unknown'


def test_the_run_view_reports_the_stop(tmp_path):
    rec = {'state': 'exited', 'exit_code': 0, 'outcome': 'handed_over', 'fire_id': 'f', 'run_id': RUN}
    assert run_view(tmp_path, rec)['terminal_outcome'] == 'handed_over'



@pytest.mark.parametrize('outcome', intended_stop.INTENDED_STOP_OUTCOMES)
def test_a_status_refresh_keeps_the_recorded_stop(tmp_path, outcome):
    from coordinator_core.ops.workflow_fire import fire

    record = {'fire_id': 'f' * 32, 'run_id': RUN, 'repo_root': str(tmp_path), 'executor': 'headless', 'state': 'exited',
              'exit_code': 0, 'driver_exit_code': 0, 'outcome': outcome, 'outcome_basis': 'on purpose'}
    assert fire._annotate_record(dict(record))['outcome'] == outcome


def _journal(monkeypatch, tmp_path: Path, *rows) -> Path:
    from coordinator_core.ops.workflow_fire import peer_delivery

    home = tmp_path / 'settings-home'
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(home))
    path = peer_delivery._message_status().codex_outcomes_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(''.join(json.dumps({'at': i, 'peer': 'machine-a', 'msg_id': 'held-m1', **row}) + '\n'
                            for i, row in enumerate(rows, 1)), encoding='utf-8')
    return path


def test_a_pending_delivery_ends_handed_over_exit_zero_with_the_record_pending(tmp_path, monkeypatch):
    _journal(monkeypatch, tmp_path, {'event': 'held'})
    result = _run(tmp_path, PENDING)
    assert (result['outcome'], result['exit_code']) == ('handed_over', 0)
    assert 'held-m1' in result['outcome_basis'] and 'stop_detail' not in result
    assert result['peer_delivery']['state'] == 'pending'
    assert [m['msg_id'] for m in result['peer_delivery']['messages']] == ['held-m1']


def test_a_pending_delivery_already_lost_ends_failed_exit_one(tmp_path, monkeypatch):
    _journal(monkeypatch, tmp_path, {'event': 'held'}, {'event': 'failed'})
    result = _run(tmp_path, PENDING)
    assert (result['outcome'], result['exit_code']) == ('failed', 1)
    assert result['peer_delivery']['state'] == 'lost'
    assert 'held-m1' in result['outcome_basis']


def test_a_pending_delivery_already_delivered_keeps_the_handover(tmp_path, monkeypatch):
    _journal(monkeypatch, tmp_path, {'event': 'held'}, {'event': 'harvested'})
    result = _run(tmp_path, PENDING)
    assert (result['outcome'], result['exit_code']) == ('handed_over', 0)
    assert result['peer_delivery']['state'] == 'delivered'


def test_a_result_with_no_pending_delivery_records_no_peer_delivery(tmp_path):
    assert 'peer_delivery' not in _run(tmp_path, {'run_id': RUN, 'delivery_pending': [{'recipient': 'x'}]})


def test_a_halted_result_beside_a_pending_one_is_not_a_handover(tmp_path):
    value = {**PENDING, 'halted_by': {'halted': 'refusal', 'reason': 'stage refused'}}
    assert _run(tmp_path, value)['outcome'] in ('failed', 'halted')
