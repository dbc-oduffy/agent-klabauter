"""A refused research.close is a failed headless fire with a non-zero driver exit, visible through fire_status."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.workflow_fire import fire, headless
from coordinator_core.ops.workflow_fire.tests.test_headless import record

REFUSED = {'leg': 'research-close', 'halted': 'close_refused', 'exit_code': 1}


def _run(tmp_path: Path, value) -> tuple[dict, Path]:
    path = record(tmp_path, 'return ' + json.dumps(value) + ';')
    return headless.execute(path), path


def _status(monkeypatch, tmp_path: Path, path: Path) -> dict:
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd: tmp_path)
    monkeypatch.setattr(fire, '_record_path', lambda d, fid: path)
    monkeypatch.setattr('coordinator_core.ops.workflow_fire.notify.refresh_record',
                        lambda p, r, observe_live=False: r)
    monkeypatch.setattr(fire, '_observe_run', lambda *a, **k: None)
    monkeypatch.setattr(fire, '_refresh_codex_title', lambda *a, **k: None)
    return fire.fire_status('test')


@pytest.mark.parametrize('value, leg', [
    ({'closed': {'committed': False, 'exit_code': 1}, 'halted_by': REFUSED}, 'research-close'),
    ({'halted_by': {**REFUSED, 'committed': False}}, 'research-close'),
    ({'closed': {'committed': False}}, 'research-close'),
    ({'halted_by': {'leg': 'pipeline-scout', 'halted': 'scout_refused'}}, 'pipeline-scout'),
])
def test_a_returned_halt_that_landed_nothing_is_halted_naming_the_leg(tmp_path, monkeypatch, value, leg):
    result, path = _run(tmp_path, value)
    assert result['exit_code'] != 0
    assert result['outcome'] == 'halted'
    assert leg in result['outcome_basis']
    view = _status(monkeypatch, tmp_path, path)
    assert view['outcome'] != 'clean'
    assert view['exit_code'] != 0


@pytest.mark.parametrize('value', [
    {'closed': {'committed': True, 'exit_code': 0}},
    {'closed': None},
    {'halted_by': {'reason': 'schema data'}},
])
def test_a_committed_or_absent_close_stays_clean(tmp_path, value):
    result, _ = _run(tmp_path, value)
    assert result['exit_code'] == 0
    assert result['outcome'] == 'clean'


def test_a_landing_dict_carrying_a_closed_record_is_not_a_close_refusal():
    landing = {'closed': {'committed': False}, 'committed': True, 'sha': 'abc'}
    assert headless._result_failure(landing, landing=True) is None
    assert 'research.close refused' in headless._result_failure({'closed': {'committed': False}})
