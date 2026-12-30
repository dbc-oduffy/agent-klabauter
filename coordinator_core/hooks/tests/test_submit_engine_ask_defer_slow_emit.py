"""The Claude hook's minted-start script waits out a run whose emit is still live and refuses only once the emit is gone.

The start replies fed to the rendered script are the production `dispatch.minted_run` answers at each emit state.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.hooks import submit_engine_ask as mod
from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_emit_budget import _RECEIPT_FAKE_JS
from coordinator_core.hooks.tests.test_submit_engine_ask_mint_or_refuse import RUN_ID
from coordinator_core.ops.dispatch_emit import minted_run, run_token
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, RUN_STAGE_FILE
from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

pytestmark = pytest.mark.complete

repo = real.repo
RUN_REL = f"{RUN_DIR_ROOT}/{RUN_ID}{RUN_SCRIPT_SUFFIX}"
_CODE_ROOT = Path(minted_run.__file__).resolve().parents[3]
_LIVE_START = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from coordinator_core.ops.dispatch_emit import minted_run\n"
    "print(json.dumps(minted_run._handler({'run_id': sys.argv[1], 'action': 'start'}, Path(sys.argv[2]))))\n"
)

_HARNESS = _RECEIPT_FAKE_JS + """
const fs = require('fs');
const { execFileSync } = require('child_process');
const src = fs.readFileSync(process.argv[2], 'utf8').replace(/^export const meta[^\\n]*\\n/, '');
const cfg = JSON.parse(process.argv[3]);
const calls = [];
const waits = [];
const _st = setTimeout;
globalThis.setTimeout = (fn, ms) => { waits.push(ms); return _st(fn, cfg.live ? ms : 0); };
const agent = async (prompt, opts) => {
  calls.push({ agent: prompt });
  if (cfg.live) {
    const out = execFileSync(cfg.live.python, ['-c', cfg.live.code, cfg.live.run_id, cfg.live.root], { cwd: cfg.live.cwd, encoding: 'utf8' });
    return _withReceipt(JSON.parse(out));
  }
  return _withReceipt(cfg.replies[Math.min(calls.length - 1, cfg.replies.length - 1)]);
};
const workflow = async (o) => { calls.push({ workflow: o }); return { done: true }; };
const run = new (Object.getPrototypeOf(async function () {}).constructor)('agent', 'workflow', src);
run(agent, workflow).then((out) => console.log(JSON.stringify({ out, calls, waits })));
"""


def _node(script: Path, tmp_path: Path, replies: list, live: dict | None = None) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness), str(script), json.dumps({"replies": replies, "live": live})],
        capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def _start(root: Path) -> dict:
    return minted_run._handler({"run_id": RUN_ID, "action": "start"}, root)


def _agent_calls(got: dict) -> int:
    return sum(1 for c in got["calls"] if "agent" in c)


def _mint_token_only(root: Path) -> None:
    run_token.mint(root, RUN_ID, RUN_REL, session_id="sess-real-emit")


def _land(root: Path) -> None:
    """The emit finishing: run dir, run script and escrowed token on disk."""
    (root / RUN_DIR_ROOT).mkdir(parents=True, exist_ok=True)
    (root / RUN_DIR_ROOT / f"{RUN_ID}{RUN_SCRIPT_SUFFIX}").write_text("export const meta = {}\n", encoding="utf-8")
    run_dir = root / RECORD_DIR_ROOT / RUN_ID
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / RUN_STAGE_FILE).write_text('{"stage": "minted"}', encoding="utf-8")












def test_start_args_predicate_stays_no_sleep_while_the_emit_is_live(repo, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(minted_run, "_wait_for_script", lambda script: pytest.fail("a predicate call slept"))
    _mint_token_only(repo)
    with minted_run.emit_scope(repo, RUN_ID):
        fresh = minted_run.start_args(repo, RUN_ID, wait=False, mint=False)
        monkeypatch.setattr(minted_run, "EMIT_MINT_GRACE_SECS", 0)
        aged = minted_run.start_args(repo, RUN_ID, wait=False, mint=False)
    assert fresh["ok"] is False and fresh.get("status") == minted_run.STATUS_EMIT_PENDING
    assert aged["ok"] is False and aged.get("status") != minted_run.STATUS_EMIT_PENDING
