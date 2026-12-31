"""A headless run's steps reach run-stage.json, workflow.fire_status and the drain sweep."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.ipc import get_op_handler
from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import ask_contract, run_token
from coordinator_core.ops.workflow_fire import fire, headless
from coordinator_core.ops.workflow_fire import op as _fire_op  # noqa: F401 -- registers workflow.fire_status

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node unavailable')

RUN = 'ask-20261222T000000-aaaaaa'
CONTROL = 'ask-20261222T000001-bbbbbb'
FIRE = 'e' * 32
SEEDED_AGE = wrd.STAGED_STALE_SECONDS + 3600
SCRIPT = (
    "phase('Execute'); await agent('w',{label:'work:C1'}); phase('Verify');"
    " await engineOp('verify.host_test_leg',{}); await agent('v',{label:'verify'}); return {};"
)


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _seed(root: Path, run_id: str) -> Path:
    directory = ask_contract.record_dir(root, run_id)
    directory.mkdir(parents=True)
    ask_contract.write_run_stage_at(directory, 'staged', now=_iso(time.time() - SEEDED_AGE), session_id='sess-e2e')
    return directory


def _stage(directory: Path) -> dict:
    return json.loads((directory / 'run-stage.json').read_text(encoding='utf-8'))


@pytest.fixture
def headless_run(tmp_path, monkeypatch):
    """Run the real runtime.mjs over SCRIPT for a seeded, fire-bound run."""
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path / 'settings-home'))
    registry = tmp_path / 'registry'
    registry.mkdir()
    monkeypatch.setattr(fire, '_registry_dir', lambda cwd=None: registry)

    directory = _seed(tmp_path, RUN)
    assert ask_contract.stamp_run_fire(tmp_path, RUN, FIRE)

    source = tmp_path / 'run.mjs'
    source.write_text('export const meta={};\n' + SCRIPT, encoding='utf-8')
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    (artifacts / 'start').touch()
    record_path = registry / f'{FIRE}.json'
    record_path.write_text(json.dumps({
        'fire_id': FIRE, 'run_id': RUN, 'script_path': str(source),
        'script_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'repo_root': str(tmp_path), 'artifact_dir': str(artifacts), 'backend': 'claude',
        'journal_path': str(artifacts / 'journal.jsonl'), 'timeout_s': 30}), encoding='utf-8')

    leg_finished: list[int] = []

    def test_leg(*args, **kwargs):
        finished = int(time.time())
        leg_finished.append(finished)
        while int(time.time()) <= finished:  # stamps resolve to one second
            time.sleep(.05)
        return {'ok': True}

    monkeypatch.setattr(headless, '_verify_test_leg', test_leg)

    spawned = []

    class CountingPopen(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            spawned.append(args[0])
            super().__init__(*args, **kwargs)

    with monkeypatch.context() as spy:
        spy.setattr(subprocess, 'Popen', CountingPopen)
        result = headless.execute(record_path, agent_runner=lambda prompt, options, **kwargs: {'done': prompt})

    assert result['exit_code'] == 0, result.get('error')
    assert len(leg_finished) == 1
    return directory, leg_finished[0], spawned


def test_fire_status_reports_the_last_step_stamped_after_the_test_leg(tmp_path, headless_run):
    directory, leg_finished, spawned = headless_run

    stage = _stage(directory)
    assert (stage['stage'], stage['phase']) == ('staged', 'verifying')
    assert stage['last_activity_at'] > _iso(leg_finished)
    assert len(spawned) == 1 and 'runtime.mjs' in spawned[0][1]

    status = get_op_handler('workflow.fire_status')({'run_id': RUN}, tmp_path)
    assert status['fire_id'] == FIRE
    assert status['stage'] == 'verifying'


def test_drain_sweep_spares_the_stamped_run_and_halts_a_silent_one(tmp_path, headless_run):
    directory = headless_run[0]
    control = _seed(tmp_path, CONTROL)
    assert ask_contract.stamp_run_phase_at(control, 'testing', now=_iso(time.time() - SEEDED_AGE))

    # The sweep reads only record dirs touched inside its window, and fresh artifacts would mask the stamp.
    then = time.time() - SEEDED_AGE
    for record in (directory, control):
        for path in (*record.rglob('*'), record):
            os.utime(path, (then, then))
    for run_id in (RUN, CONTROL):
        assert not run_token.is_live(tmp_path, run_id)

    drain._sweep_stalled_launcher_children(str(tmp_path), time.time())

    assert not (directory / 'halted.json').exists()
    marker = json.loads((control / 'halted.json').read_text(encoding='utf-8'))
    assert marker['halted'] == drain.RUN_DIED_MID_STAGE
