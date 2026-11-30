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
  const receipt = _receiptCheckReply(prompt, opts);
  if (receipt !== undefined) return receipt;
  calls.push({ agent: prompt });
  if (cfg.live) {
    const out = execFileSync(cfg.live.python, ['-c', cfg.live.code, cfg.live.run_id, cfg.live.root], { cwd: cfg.live.cwd, encoding: 'utf8' });
    return JSON.parse(out);
  }
  return cfg.replies[Math.min(calls.length - 1, cfg.replies.length - 1)];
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


@pytest.mark.spawns_process
def test_start_waits_out_a_live_emit_then_starts_the_run(repo, tmp_path):
    _mint_token_only(repo)
    with minted_run.emit_scope(repo, RUN_ID):
        pending = [_start(repo), _start(repo)]
    assert all(r["status"] == minted_run.STATUS_EMIT_PENDING and r["ok"] is False for r in pending), pending
    assert not (repo / RECORD_DIR_ROOT / RUN_ID).exists()
    _land(repo)
    landed = _start(repo)
    assert landed["ok"] is True, landed
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [*pending, landed])
    assert _agent_calls(got) == 3
    assert got["waits"] == [2000, 2000]
    assert got["out"] == {"done": True}
    assert [c["workflow"]["scriptPath"] for c in got["calls"] if "workflow" in c] == [f"{repo.as_posix()}/{RUN_REL}"]


@pytest.mark.spawns_process
def test_start_refuses_never_created_once_the_emit_is_gone(repo, tmp_path):
    _mint_token_only(repo)
    refused = _start(repo)
    assert refused["ok"] is False and refused.get("status") != minted_run.STATUS_EMIT_PENDING, refused
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [refused])
    assert _agent_calls(got) == 1 and got["waits"] == []
    assert got["out"]["status"] == "failed" and got["out"]["run_id"] == RUN_ID
    assert minted_run.REFUSAL_NEVER_CREATED in got["out"]["error"]


@pytest.mark.spawns_process
def test_a_dead_emit_pid_stops_the_wait(repo, tmp_path):
    _mint_token_only(repo)
    rec = minted_run._emit_record_path(repo, RUN_ID)
    rec.parent.mkdir(parents=True, exist_ok=True)
    rec.write_text(json.dumps({"pid": 2**22 + 12345, "run_id": RUN_ID}), encoding="utf-8")
    refused = _start(repo)
    assert refused.get("status") != minted_run.STATUS_EMIT_PENDING and not rec.exists(), refused
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [refused])
    assert _agent_calls(got) == 1 and got["out"]["status"] == "failed"


@pytest.mark.spawns_process
def test_the_wait_is_bounded_when_the_emit_never_lands(repo, tmp_path):
    _mint_token_only(repo)
    with minted_run.emit_scope(repo, RUN_ID):
        pending = _start(repo)
    got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [pending])
    assert got["out"]["status"] == "failed" and got["out"]["run_id"] == RUN_ID
    assert 1 < _agent_calls(got) <= 100
    assert sum(got["waits"]) <= 130_000


@pytest.mark.spawns_process
def test_a_seven_second_emit_is_waited_out_on_live_start_replies(repo, tmp_path):
    """A thread holds the emit for 7s, then lands the run dir and script; every start reply is the live op's answer."""
    _mint_token_only(repo)
    held = threading.Event()

    def _emit() -> None:
        with minted_run.emit_scope(repo, RUN_ID):
            held.set()
            time.sleep(7)
            _land(repo)

    emitter = threading.Thread(target=_emit)
    emitter.start()
    assert held.wait(10)
    live = {"python": sys.executable, "code": _LIVE_START, "run_id": RUN_ID, "root": str(repo), "cwd": str(_CODE_ROOT)}
    try:
        got = _node(mod._write_minted_start_script(repo, [RUN_ID]), tmp_path, [], live=live)
    finally:
        emitter.join()
    assert got["out"] == {"done": True}, got["out"]
    assert _agent_calls(got) >= 3
    assert got["waits"] and set(got["waits"]) == {minted_run.EMIT_RETRY_AFTER_SECS * 1000}
    assert [c["workflow"]["scriptPath"] for c in got["calls"] if "workflow" in c] == [f"{repo.as_posix()}/{RUN_REL}"]


def test_start_args_predicate_stays_no_sleep_while_the_emit_is_live(repo):
    _mint_token_only(repo)
    with minted_run.emit_scope(repo, RUN_ID):
        out = minted_run.start_args(repo, RUN_ID, wait=False, mint=False)
    assert out["ok"] is False and out.get("status") != minted_run.STATUS_EMIT_PENDING
