"""End-to-end bench of the production `_append_canonical_usage` against synthetic parent ledgers.

Run: python -m coordinator_core.codex_runner.usage_ledger_bench --events 1000,10000
Prints one JSON line per ledger size for the timed append.
"""
import argparse
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

SETTINGS_KEY = 'COORDINATOR_SETTINGS_HOME'
LOCK_KEY = 'COORDINATOR_LOCK_ROOT'
BUDGET_MS = 500.0


def _event(parent: str, index: int) -> dict:
    child = str(uuid.uuid5(uuid.NAMESPACE_URL, f'bench-child-{index}'))
    usage = {'input_tokens': 1000 + index, 'output_tokens': 100, 'cache_read_input_tokens': 500,
             'cache_creation_input_tokens': 0}
    payload = {
        'session_id': child, 'parent_session_id': parent, 'request_id': f'bench-fire-{index}:1',
        'provider': 'codex', 'model': 'gpt-6-astra', 'effort': 'high', 'service_tier': 'standard',
        'usage_format': 'coordinator-canonical-v1', 'usage': usage, 'exec_thread_total': dict(usage),
        'model_evidence': {'session_id': child, 'source': 'session_start_payload', 'session_source': 'startup',
                           'registry_path': 'x' * 700},
        'native_total_usage': {'input_tokens': 1500 + index, 'output_tokens': 100},
    }
    return {'type': 'coordinator_usage', 'timestamp': '2026-12-04T00:00:00+00:00', 'payload': payload}


def _receipt(parent: str, tag: str) -> dict:
    return {
        'native_thread_id': str(uuid.uuid5(uuid.NAMESPACE_URL, f'bench-new-{tag}')),
        'broker_root_session_id': parent, 'broker_fire_id': f'bench-new-{tag}', 'broker_request_id': 1,
        'backend': 'codex', 'model': 'unknown', 'effort': 'unknown', 'native_turn_id': 'unknown',
        'native_total_usage': 'unknown',
        'usage_events': [{'input_tokens': 100, 'cached_input_tokens': 60, 'cache_write_input_tokens': 0,
                          'output_tokens': 12, 'reasoning_output_tokens': 5}],
    }


def _timed(workflow, receipt: dict) -> dict:
    real_loads, parsed = json.loads, [0]

    def counting_loads(*args, **kwargs):
        parsed[0] += 1
        return real_loads(*args, **kwargs)

    json.loads = counting_loads
    try:
        started = time.process_time()
        result = workflow._append_canonical_usage(receipt)
        elapsed = (time.process_time() - started) * 1000
    finally:
        json.loads = real_loads
    return {'result': result, 'parsed_lines': parsed[0], 'process_ms': round(elapsed, 3)}


def run_size(workflow, base: Path, events: int) -> dict:
    scratch = base / f'usage-ledger-bench-{os.getpid()}-{events}'
    home = scratch / 'settings'
    saved = {key: os.environ.get(key) for key in (SETTINGS_KEY, LOCK_KEY)}
    try:
        home.mkdir(parents=True)
        os.environ[SETTINGS_KEY] = str(home)
        os.environ[LOCK_KEY] = str(scratch / 'locks')
        parent = str(uuid.uuid5(uuid.NAMESPACE_URL, f'bench-parent-{events}'))
        ledger = home / 'state' / 'codex-usage' / f'{parent}.jsonl'
        ledger.parent.mkdir(parents=True)
        with ledger.open('w', encoding='utf-8', newline='\n') as stream:
            for index in range(events):
                stream.write(json.dumps(_event(parent, index), ensure_ascii=False) + '\n')
        chars = len(ledger.read_text(encoding='utf-8'))
        warm = _timed(workflow, _receipt(parent, 'warmup'))
        timed = _timed(workflow, _receipt(parent, 'timed'))
        result = timed['result']
        ok = (result.get('status') == 'appended' and timed['process_ms'] < BUDGET_MS
              and warm['result'].get('status') == 'appended' and warm['process_ms'] < BUDGET_MS)
        line = {'events': events, 'ledger_chars': chars, 'status': result.get('status'),
                'parsed_lines': timed['parsed_lines'], 'process_ms': timed['process_ms'],
                'warmup_status': warm['result'].get('status'), 'warmup_parsed_lines': warm['parsed_lines'],
                'warmup_rebuild_process_ms': warm['process_ms'], 'within_budget': ok}
        if result.get('status') != 'appended':
            line['reason'] = result.get('reason')
        if warm['result'].get('status') != 'appended':
            line['warmup_reason'] = warm['result'].get('reason')
        return line
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(scratch, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--events', required=True, help='comma-separated ledger sizes, e.g. 1000,10000')
    args = parser.parse_args(argv)
    home = os.environ.get(SETTINGS_KEY)
    if not home:
        print(f'refusing: {SETTINGS_KEY} is unset; set it to the scratch root for bench ledgers', file=sys.stderr)
        return 2
    try:
        sizes = [int(part) for part in args.events.split(',') if part.strip()]
    except ValueError:
        print('refusing: --events must be comma-separated integers', file=sys.stderr)
        return 2
    from coordinator_core.codex_runner import workflow
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    base = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix='bench-') if Path(home).is_dir() else Path(home)
    try:
        for size in sizes:
            print(json.dumps(run_size(workflow, base, size)), flush=True)
    finally:
        shutil.rmtree(base, ignore_errors=True)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
