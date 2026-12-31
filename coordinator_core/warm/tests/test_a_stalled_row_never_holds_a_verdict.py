"""The telemetry row of a guard question follows its verdict: a drive that stalls the row's repository
lookup neither delays nor changes the answer. Also pins what a stall record says of a question without a claim.

A real worker process; the command is question text and nothing runs it.
"""

from __future__ import annotations

import json
import sys
import time

import pytest

from coordinator_core.warm import server

_STALL_SECS = 8.0


def _init_on_a_stalled_drive(*args) -> None:
    server._worker_process_init(*args)
    from coordinator_core import ipc, lifecycle

    ipc.allow_unstamped_dispatch_under_pytest()
    real = lifecycle.git_common_dir

    def _stalled(root):
        if sys._getframe(1).f_globals["__name__"].endswith("telemetry.op_latency"):
            time.sleep(_STALL_SECS)
        return real(root)

    lifecycle.git_common_dir = _stalled


@pytest.mark.deliberate_wall_clock(reason="the row's write stands still; the verdict must not wait for it")
@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_verdict_does_not_wait_for_its_row(tmp_path) -> None:
    pool = server.concurrent.futures.ProcessPoolExecutor(
        max_workers=1, mp_context=server.multiprocessing.get_context(server._POOL_START_METHOD),
        initializer=_init_on_a_stalled_drive, initargs=(str(tmp_path / "err"), None, None, False, True),
    )
    try:
        payload = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "git stash"},
                   "session_id": "row", "cwd": str(tmp_path)}
        frame = {"jsonrpc": "2.0", "id": 1, "method": "hooks.dispatch_event", "params": payload}
        pool.submit(server._prewarm_noop).result(120.0)
        pool.submit(server._import_hook_chain).result(120.0)
        for _ in range(2):  # the second one meets the first one's row still stuck
            began = time.monotonic()
            out = pool.submit(server._pool_dispatch_worker, dict(frame), None).result(60.0)
            took = time.monotonic() - began
            assert "deny" in json.dumps(out["result"]), out
            assert took < _STALL_SECS, f"the verdict waited {took:.1f} s for its row"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def test_a_record_of_a_question_without_a_claim_does_not_say_that_no_worker_took_it(tmp_path) -> None:
    text = server._write_stall_stub(tmp_path / "a", None, key="overdue-1", leg="x").read_text(encoding="utf-8")
    assert "key-worker-pid: none (no claim is recorded for this key; a worker may be running it)" in text
    text = server._write_stall_stub(tmp_path / "b", tmp_path / "unclaimed", key="k", leg="x").read_text(encoding="utf-8")
    assert "key-worker-pid: none (no worker claimed this key)" in text
