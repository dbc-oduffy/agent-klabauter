"""A headless fire of a deferred wrapper whose dispatch.emit outlasts 5s starts the emitted run, and a failed one halts with the token's sizing_rel."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import deferred_emit_script, minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.workflow_fire import headless

pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='node unavailable')

RUN = 'ask-20261128T120000-abcdef'
SIZING = 'state/sizings/2026-11/2026-11-28-slow-emit.yaml'
CALLER = '11111111-1111-4111-8111-111111111111'
SCRIPT_REL = f'scratch/warp/{RUN}.workflow.mjs'
EMITTED = "export const meta={}; return {ok:true, started:true};"
SLOW_EMIT_SECS = 7.0


def _fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, writes_script: bool, emit_secs: float,
    timeout_s: int = 90, blocks: bool = False,
):
    """A repo, a defer wrapper and a fire record; `dispatch.emit` is stubbed to mint the run and land the script after `emit_secs`.

    `blocks=False`: the stub returns at once and the script lands later (the emit outlasts its own reply).
    `blocks=True`: the stub itself blocks `emit_secs`, then returns with the script and receipt on disk.
    """
    repo = tmp_path / 'repo'
    (repo / '.git').mkdir(parents=True)
    wrapper = deferred_emit_script.write_deferred_script(repo, {'ask_brief': 'x', 'preminted_run_id': RUN})
    artifacts = tmp_path / 'artifacts'
    artifacts.mkdir()
    (artifacts / 'start').touch()
    record_path = tmp_path / 'record.json'
    record_path.write_text(json.dumps({
        'fire_id': 'slow-emit', 'script_path': str(wrapper), 'script_sha256': hashlib.sha256(wrapper.read_bytes()).hexdigest(),
        'repo_root': str(repo), 'artifact_dir': str(artifacts), 'backend': 'codex', 'caller_session_id': CALLER,
        'journal_path': str(artifacts / 'journal.jsonl'), 'timeout_s': timeout_s}), encoding='utf-8')
    emitted_at: list[float] = []

    async def dispatch_message(message):
        assert message['method'] == 'dispatch.emit'
        rd = record_dir(repo, RUN)
        rd.mkdir(parents=True)
        (rd / 'run-stage.json').write_text(json.dumps({'stage': 'minted'}), encoding='utf-8')
        token = run_token.mint(repo, RUN, SCRIPT_REL, session_id=CALLER, sizing_rel=SIZING)
        run_token.escrow(repo, RUN, token)
        digest = hashlib.sha256(EMITTED.encode('utf-8')).hexdigest()

        def land_script():
            script = repo / SCRIPT_REL
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_bytes(EMITTED.encode('utf-8'))
            script.with_name(script.name + '.emitted.json').write_text(
                json.dumps({'session_id': CALLER, 'sha256': digest}), encoding='utf-8')
            emitted_at.append(time.monotonic())

        if writes_script and blocks:
            await asyncio.sleep(emit_secs)
            land_script()
        elif writes_script:
            timer = threading.Timer(emit_secs, land_script)
            timer.daemon = True
            timer.start()
        else:
            emitted_at.append(time.monotonic())
        return {'jsonrpc': '2.0', 'id': 1, 'result': {'path': SCRIPT_REL, 'run_id': RUN, 'sha256': digest, 'fire_args': {}}}

    monkeypatch.setattr('coordinator_core.ipc.dispatch_message', dispatch_message)
    monkeypatch.setattr('coordinator_core.warm.skew.compute_client_token', lambda root: 'token')
    return repo, record_path, emitted_at


def _leg_report(result: dict) -> str:
    journal = Path(result['journal_path']).read_text(encoding='utf-8') if result.get('journal_path') else ''
    return f"error={result.get('error')!r}; halted_runs={result.get('halted_runs')!r}; journal_tail={journal[-1200:]!r}"


def test_a_deferred_start_waits_for_an_emit_slower_than_the_script_wait(tmp_path, monkeypatch):
    assert SLOW_EMIT_SECS > minted_run.SCRIPT_WAIT_SECS
    repo, record_path, emitted_at = _fixture(tmp_path, monkeypatch, writes_script=True, emit_secs=SLOW_EMIT_SECS)

    result = headless.execute(record_path, terminal_runner=lambda *a: None)

    halted = record_dir(repo, RUN) / 'halted.json'
    assert result['exit_code'] == 0 and result.get('result', {}).get('started') is True, (
        'the headless root binding ran before the 7s emit landed its script (leg: headless.execute respond() '
        'dispatch.emit branch, headless._emitted_host_root script resolve, right after headless._invoke_source returns; '
        f'not the minted_run.start_args {minted_run.SCRIPT_WAIT_SECS:g}s poll); ' + _leg_report(result))
    assert emitted_at and not halted.exists()


def test_a_synchronous_emit_that_blocks_seven_seconds_starts_the_run(tmp_path, monkeypatch):
    assert SLOW_EMIT_SECS > minted_run.SCRIPT_WAIT_SECS
    repo, record_path, emitted_at = _fixture(
        tmp_path, monkeypatch, writes_script=True, emit_secs=SLOW_EMIT_SECS, blocks=True)

    result = headless.execute(record_path, terminal_runner=lambda *a: None)

    halted = record_dir(repo, RUN) / 'halted.json'
    assert result['exit_code'] == 0 and result.get('result', {}).get('started') is True, _leg_report(result)
    assert emitted_at and not halted.exists()


def test_a_forced_script_missing_halt_carries_the_token_sizing_rel(tmp_path, monkeypatch):
    repo, record_path, _ = _fixture(tmp_path, monkeypatch, writes_script=False, emit_secs=0.0, timeout_s=12)

    result = headless.execute(record_path, terminal_runner=lambda *a: None)

    halted = record_dir(repo, RUN) / 'halted.json'
    assert result['exit_code'] == 1, _leg_report(result)
    assert halted.is_file(), 'a failed defer fire left no halted.json for the minted run: ' + _leg_report(result)
    assert json.loads(halted.read_text(encoding='utf-8')).get('sizing_rel') == run_token._read_rec(repo, RUN)['sizing_rel'] == SIZING
