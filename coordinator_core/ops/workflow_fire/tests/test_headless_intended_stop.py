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
CASES = [
    ('handed_over', {'run_id': RUN, 'halted_by': {'halted': 'research', 'kind': 'research', 'route': 'research',
                                                  'reason': "research sizing s.yaml: the run's `fire` entry is the one call",
                                                  'fire': [FIRE]}}),
    ('parked', {'run_id': RUN, 'halted_by': {'halted': 'parked', 'reason': 'parked after plan: stop_after=plan'}}),
    ('parked', {'run_id': RUN, 'halted_by': {'halted': 'parked', 'reason': 'parked: stage-wait: x', 'waits_on': ['r1']}}),
    ('waiting_for_answer', {'run_id': RUN, 'halted_by': {'halted': 'needs_context', 'reason': 'which repo?'}}),
    ('waiting_for_answer', {'run_id': RUN, 'halted_by': {'halted': 'refusal', 'belt_commissions_open': True,
                                                         'reason': 'research belt commissions still need answers'}}),
]
FAULTS = [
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
