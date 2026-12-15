"""A BaseException that ends the headless owner mid-run leaves a durable halted.json before it propagates."""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import failed_fire_halt, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import headless

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node unavailable')

RUN_ID = 'warp-2026-12-15-owner-exit-0a1b2c-20261215T000000-aaaaaa'
_SCRIPT = ("export const meta={}; return {next_action:{op:'dispatch.terminal_commit',params:{run_id:'" + RUN_ID + "'}}};")


def _fire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv('COORDINATOR_SETTINGS_HOME', str(tmp_path / 'settings'))
    monkeypatch.setattr(halted_run, '_schedule_resume_build', lambda *_a, **_k: None)
    monkeypatch.setattr(failed_fire_halt, '_commit', lambda *a, **k: {'committed': True, 'sha': 'abc'})
    source = tmp_path / f'{RUN_ID}.workflow.mjs'
    source.write_text(_SCRIPT, encoding='utf-8')
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    (artifacts / 'start').touch()
    record_dir(tmp_path, RUN_ID).mkdir(parents=True)
    path = tmp_path / 'record.json'
    path.write_text(json.dumps({
        'fire_id': 'test', 'script_path': str(source), 'script_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'repo_root': str(tmp_path), 'artifact_dir': str(artifacts), 'backend': 'codex',
        'journal_path': str(artifacts / 'journal.jsonl'), 'timeout_s': 10}), encoding='utf-8')
    return path


def _halted(tmp_path: Path) -> dict:
    return json.loads((record_dir(tmp_path, RUN_ID) / halted_run.HALTED_FILE).read_text(encoding='utf-8'))


@pytest.mark.parametrize('exit_exc', [KeyboardInterrupt, SystemExit])
def test_owner_exit_writes_halted_json_and_propagates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exit_exc) -> None:
    path = _fire(tmp_path, monkeypatch)

    def die(*_args):
        raise exit_exc()

    with pytest.raises(exit_exc):
        headless.execute(path, terminal_runner=die)
    marker = _halted(tmp_path)
    assert marker['status'] == halted_run.STATUS_HALTED
    assert 'owner exited' in marker['reason'] and exit_exc.__name__ in marker['reason']


def test_ordinary_failure_still_halts_through_the_exception_arm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _fire(tmp_path, monkeypatch)

    def fail(*_args):
        raise RuntimeError('landing broke')

    result = headless.execute(path, terminal_runner=fail)
    assert result['exit_code'] == 1 and 'owner exited' not in result['error']
    assert _halted(tmp_path)['status'] == halted_run.STATUS_HALTED


def test_clean_run_writes_no_halt_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _fire(tmp_path, monkeypatch)
    result = headless.execute(path, terminal_runner=lambda *a: {'committed': True, 'sha': 'abc'})
    assert result['exit_code'] == 0
    assert not (record_dir(tmp_path, RUN_ID) / halted_run.HALTED_FILE).exists()
