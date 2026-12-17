"""Incident pin: a twin the loop reads a stage reply through keeps its own reader call at depth 0.

The runtime refuses `workflow()` from a child workflow. A script nothing started as a child reads its stage-reply
sidecar through `reply_sidecar.READ_STAGE_SIDECAR_JS` at depth 0; the harness runs it for real and throws the nesting
refusal from every `workflow()` call made below the top level."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.hooks.tests import test_submit_engine_ask_real_emit as real
from coordinator_core.hooks.tests.test_submit_engine_ask_mint_or_refuse import RUN_ID, _mint
from coordinator_core.ops.dispatch_emit.nested_run_contract import staged_twin_rel
from coordinator_core.ops.dispatch_emit.reply_sidecar import READ_STAGE_SIDECAR_JS, VERIFY_REPLY_JS

pytestmark = [pytest.mark.spawns_process, pytest.mark.complete]

repo = real.repo
NESTING = "workflow() cannot be called from within a child workflow — nesting is limited to one level"
MANIFEST_TEXT = json.dumps({"rows": [{"id": "C0"}, {"id": "C1"}]}, separators=(",", ":"))
HANDLE = {
    "path": "state/warp/manifest.json",
    "sha256": hashlib.sha256(MANIFEST_TEXT.encode("ascii")).hexdigest(),
    "bytes": len(MANIFEST_TEXT),
}

_HARNESS = r"""
const fs = require('fs');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const cfg = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));
const calls = [];
const strip = (s) => s.replace(/^export const meta/m, 'const meta');
async function runScript(path, args, depth, engineOp) {
  const workflow = async (spec, positionalArgs) => {
    calls.push({ depth, scriptPath: String(spec.scriptPath) });
    if (depth >= 1) throw new Error(cfg.nesting);
    return runScript(spec.scriptPath, positionalArgs, depth + 1, undefined);
  };
  const agent = async (_prompt, opts) => {
    const queue = (cfg.agentReplyQueue || {})[opts && opts.label];
    if (queue && queue.length) return queue.shift();
    return (cfg.agentReplies || {})[opts && opts.label] || {};
  };
  const src = strip(fs.readFileSync(path, 'utf8'));
  return new AsyncFunction('workflow', 'args', 'agent', 'engineOp', src)(workflow, args, agent, engineOp);
}
const engineOp = cfg.emitReply ? async () => cfg.emitReply : undefined;
runScript(process.argv[2], undefined, 0, engineOp).then(
  (out) => console.log(JSON.stringify({ out, calls })),
  (err) => console.log(JSON.stringify({ error: String((err && err.message) || err), calls })),
);
"""

# The twin holds the real adopt tail: a reader it does not run itself is answered with `stage_pending` carrying the handle.
_ADOPTING_TWIN_JS = (
    "export const meta = {}\n"
    + VERIFY_REPLY_JS
    + READ_STAGE_SIDECAR_JS
    + "const _read = await _readStageSidecar(__HANDLE__, __ROOT__);\n"
    "if (_read.fail) return { halted_by: { halted: 'stage-reply-handle', reason: 'stage reply sidecar does not match its handle: ' + _read.fail } };\n"
    "if (_read.defer) return { stage_pending: { handle: __HANDLE__, read_deferred: true } };\n"
    "if (!_read.manifest) return { stage_pending: { handle: __HANDLE__ } };\n"
    "return { stage: 'first', rows: _read.manifest.rows.map((r) => r.id) };\n"
)
FIRST_STAGE = {"stage": "first", "rows": ["C0", "C1"]}


_READ_STAGE_JS = (
    "export const meta = {}\n"
    + VERIFY_REPLY_JS
    + READ_STAGE_SIDECAR_JS
    + "const _read = await _readStageSidecar(__HANDLE__, __ROOT__);\n"
    "if (_read.fail) return { halted_by: { halted: 'stage-reply-handle', reason: 'stage reply sidecar does not match its handle: ' + _read.fail } };\n"
    "return { stage: 'done', rows: _read.manifest.rows.map((r) => r.id) };\n"
)


def _reader_holding_script(root: Path) -> str:
    """A run script that reads its stage reply through the real `_readStageSidecar`."""
    reader = root / "scratch" / "stage-readers" / f"{HANDLE['sha256']}.js"
    reader.parent.mkdir(parents=True, exist_ok=True)
    reader.write_text(f"return {json.dumps(MANIFEST_TEXT)};\n", encoding="utf-8", newline="")
    return _READ_STAGE_JS.replace("__HANDLE__", json.dumps(HANDLE)).replace("__ROOT__", json.dumps(root.as_posix()))


def _put(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")
    return path


def _node(script: Path, tmp_path: Path, cfg: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    harness = tmp_path / "defer-nesting-harness.js"
    harness.write_text(_HARNESS, encoding="utf-8")
    cfg_file = tmp_path / "defer-nesting-cfg.json"
    cfg_file.write_text(json.dumps({**cfg, "nesting": NESTING}), encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness), str(script), str(cfg_file)],
        capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _adopting_twin(root: Path) -> str:
    path = root / "scratch" / "stage-readers" / f"{HANDLE['sha256']}.js"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"return {json.dumps(MANIFEST_TEXT)};\n", encoding="utf-8", newline="")
    return _ADOPTING_TWIN_JS.replace("__HANDLE__", json.dumps(HANDLE)).replace("__ROOT__", json.dumps(root.as_posix()))


def _no_nesting(got: dict) -> None:
    assert NESTING not in json.dumps(got, ensure_ascii=False), got
    assert "error" not in got, got
    assert not [c for c in got["calls"] if c["depth"] >= 1], got["calls"]


def test_a_twin_fired_top_level_still_reads_its_reply_through_the_reader(repo, tmp_path):
    """A script nothing started as a child keeps its own reader call, at depth 0."""
    _mint(repo, script=False)
    twin = _put(repo, staged_twin_rel(RUN_ID, HANDLE["sha256"]), _adopting_twin(repo))
    got = _node(twin, tmp_path, {})
    _no_nesting(got)
    assert got["out"] == FIRST_STAGE, got
    assert [c["depth"] for c in got["calls"]] == [0], got["calls"]
