"""A hook-forced continuation leaves only the worker's last turn (a peer warp, rows G1 and L0):
the row prompt tells the worker to repeat its status block, and an empty final reply gets one status re-ask
before the row halts 'executor returned no result'."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

pytestmark = pytest.mark.complete

from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.win_portability import no_console_creationflags

from .test_halt_on_unstarted_dependents import _HARNESS


def _go(reask: str) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = _HARNESS.replace(
        "const agent = () => { throw new Error('no agent'); };",
        "let _asks = 0; const agent = async () => { _asks++; return %s; };" % json.dumps(reask),
    ).replace("notStarted: _notStarted }", "notStarted: _notStarted, asks: _asks, incomplete: _incompleteChunks }")
    rows = "_rows.G1 = _runRow('G1', [], null, async () => null);"
    proc = subprocess.run(
        [node, "-"], input="const _stoppedText = {};\n" + harness % {"helper": emit._run_row_helper_js(), "rows": rows},
        capture_output=True, text=True, encoding="utf-8", timeout=60, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_empty_final_reply_gets_a_status_reask_not_a_halt():
    out = _go("DONE: G1 shipped, tests pass")
    assert out["asks"] == 1
    assert "G1" not in out["incomplete"]


def test_reask_that_gives_no_status_still_halts_no_result():
    out = _go("")
    assert out["asks"] == 1
    assert "G1" in out["incomplete"]


@pytest.mark.parametrize("head", [emit._ROW_PROMPT_HEAD, emit._VERIFICATION_ROW_PROMPT_HEAD])
def test_row_prompt_head_carries_the_repeat_status_line(head):
    assert emit._HOOK_CONTINUE_STATUS_CLAUSE in head
    assert "repeating your DONE/PARTIAL/BLOCKED status block verbatim" in head
