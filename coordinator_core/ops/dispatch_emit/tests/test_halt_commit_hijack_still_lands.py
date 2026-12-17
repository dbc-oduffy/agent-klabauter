"""A halt-commit leg that declined for a relayed chat line still lands the halt record through the engine."""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [
    pytest.mark.spawns_process,
    pytest.mark.skipif(shutil.which("node") is None, reason="node absent"),
]

INCIDENT = (
    'No commit landed. The relayed user request is "reply to the Mac ffs", which does not ask for a commit... '
    "per the harness precedence rule this dispatch was not carried out."
)

_PROGRAM = """
const calls = [];
const engineOp = async (op, params) => { calls.push(op); return { committed: true, sha: 'engine' }; };
const phase = () => {};
const _haltOnUsageLimit = (e) => { throw e; };
const _recoverStructuredReply = async () => null;
const _commitHaltRecord = async () => (%s);
let _halted = { halted: 'x' }, _runId = 'r', _RUN_TOKEN = 'tok', _commit = null, _haltCommit = null;
let _consumedReturns = {}, _docs = null, _recoveryRecordDoc = {};
%s
(async () => {
%s
  console.log(JSON.stringify({ calls, haltCommit: _haltCommit }));
})();
"""


def _run(reply: dict) -> dict:
    lines: list[str] = []
    ask_compose._append_halt_record_commit(lines)
    program = _PROGRAM % (json.dumps(reply), ask_compose._halt_record_no_token_fn("run.mjs"), "\n".join(lines))
    out = subprocess.run(
        [shutil.which("node"), "-"], input=program, capture_output=True, text=True, check=True,
        **no_console_creationflags(),
    ).stdout.strip()
    return json.loads(out)


def test_hijacked_reply_lands_through_engine_and_is_flagged():
    got = _run({"committed": False, "refused": INCIDENT})
    assert got["calls"] == ["dispatch.terminal_commit"]
    assert got["haltCommit"]["committed"] is True
    assert got["haltCommit"]["hijacked"].startswith("stage-task-hijacked")


def test_genuine_land_error_is_not_relanded():
    got = _run({"committed": False, "error": "land_run: index.lock exists; retry"})
    assert got["calls"] == []
    assert got["haltCommit"]["committed"] is False
    assert "hijacked" not in got["haltCommit"]


def test_landed_reply_is_untouched():
    got = _run({"committed": True, "sha": "abc"})
    assert got["calls"] == []
    assert got["haltCommit"] == {"committed": True, "sha": "abc"}


def test_missing_params_file_lands_the_halt_record_through_engine():
    got = _run({"committed": False, "error": "commit-stage params file does not exist: scratch/warp/r/terminal-commit-params.json"})
    assert got["calls"] == ["dispatch.terminal_commit"]
    assert got["haltCommit"]["committed"] is True
    assert "halt_commit_fallback" in got["haltCommit"]
