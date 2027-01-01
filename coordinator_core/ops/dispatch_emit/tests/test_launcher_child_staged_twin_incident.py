"""Incident pin: a nested launcher child receives no `args` and may not call `workflow()`, so the launcher starts an
XS child a second time through the engine-written staged twin of its script.

The launcher `fan_launcher.write_launcher` renders runs under node with a top-level `workflow(spec)` that loads
`spec.scriptPath` and runs it with `args` undefined; inside every child `workflow()` records the call and throws the
runtime's nesting refusal. The slot line and the twin path are spelled out here, not imported."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, fan_launcher, reply_sidecar, run_token
from coordinator_core.ops.dispatch_emit import nested_run_contract as nrc
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests._child_script_reads import assert_twin_calls_no_workflow
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.ops.dispatch_emit.tests.conftest import HOST_GATE_ONCE_JS, REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (
    _BLITZ_FN,
    _LANDED,
    _MET,
    _RESUME,
    _SIZING,
    big_manifest,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_NESTING = "workflow() cannot be called from within a child workflow — nesting is limited to one level"
_RUN_ID = "run-1"
_SLOT = "const _STAGED_INLINE = null;"
_SHA_MISMATCH = (
    "stage reply sidecar does not match its handle: reply text sha256 does not match the handle"
)

_PROGRAM = r"""
const fs = require('fs');
const cfg = JSON.parse(process.env.CFG);
const launcherSrc = fs.readFileSync(process.env.LAUNCHER_FILE, 'utf8');
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const strip = (s) => s.replace(/^export const meta/m, 'const meta');
const topCalls = [];
const childWorkflowCalls = [];
const childResults = [];
const agent = async (prompt, opts) => {
  const label = opts && opts.label;
  if (String(prompt).includes('dispatch.xs_verify_verdict ')) return { fast: true, verify: cfg.verify };
  if (label === 'halt-commit' || label === 'commit') return cfg.commit;
  if (label === 'verify') return cfg.verify;
  if (cfg.replies[label] !== undefined) return cfg.replies[label];
  return {};
};
const parallel = async (xs) => Promise.all(xs.map((f) => f()));
const noop = async () => ({});
const childWorkflow = async (spec) => {
  childWorkflowCalls.push(String(spec && spec.scriptPath));
  throw new Error(cfg.nesting);
};
const topWorkflow = async (spec, positionalArgs) => {
  topCalls.push({ scriptPath: String(spec.scriptPath), argsUndefined: positionalArgs === undefined, argKeys: Object.keys(positionalArgs || {}) });
  const body = strip(fs.readFileSync(spec.scriptPath, 'utf8'));
  _gateServed = false;
  const child = new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'workflow', body);
  const result = await child(positionalArgs, agent, parallel, noop, () => {}, childWorkflow);
  childResults.push(result);
  return result;
};
const launcher = new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'workflow', strip(launcherSrc));
launcher(undefined, agent, parallel, noop, () => {}, topWorkflow)
  .then((result) => console.log(JSON.stringify({ result, topCalls, childWorkflowCalls, childResults })))
  .catch((e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


def _child_script(monkeypatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "xs")
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id=_RUN_ID, session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path=f"scratch/warp/{_RUN_ID}.workflow.mjs", in_run_commit=True, launcher_child=True, **REVIEW_KW,
    )


def _stage(root: Path, monkeypatch, bulk: int = 0) -> dict:
    """Lay down the emitted child script, mint and escrow the run token, then the manifest sidecar whose twin inlines it."""
    script = _child_script(monkeypatch)
    script_path = root / f"scratch/warp/{_RUN_ID}.workflow.mjs"
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script, encoding="utf-8", newline="")
    (root / ".git").mkdir(exist_ok=True)
    token = run_token.mint(root, _RUN_ID, script_path.relative_to(root).as_posix())
    assert run_token.escrow(root, _RUN_ID, token)
    manifest = big_manifest(3)
    if bulk:
        manifest = {**manifest, "write_baseline": {f"pkg/bulk/file_{i:06d}.py": f"{i:064x}" for i in range(bulk)}}
    handle = reply_sidecar.write_reply(root, root / f"state/warp/{_RUN_ID}/manifest.json", manifest)
    twin = root / f"scratch/warp/{_RUN_ID}.staged-{handle['sha256']}.workflow.mjs"
    return {"script": script, "script_path": script_path, "manifest": manifest, "handle": handle, "twin": twin}


def _launcher(root: Path, reply: dict) -> Path:
    child = fan_launcher.LaunchChild(
        run_id=_RUN_ID, sizing_rel=_SIZING, emit_params={"ask": True, "sizing_path": _SIZING, "reserved_run_id": _RUN_ID},
    )
    return fan_launcher.write_launcher(root, "ask-parent", [child], "sess-1", [reply])


def _run(root: Path, staged: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    gate = {
        "arm": "xs", "halt": None, "baton": None, "resume_ledger": _RESUME, "tshirt": "XS",
        "route": "spec-dispatch", "stage_reply": {"manifest_handle": staged["handle"]},
    }
    reply = {"path": staged["script_path"].as_posix(), "run_id": _RUN_ID, "fire_args": {"repoRoot": root.as_posix()}}
    cfg = {
        "run_id": _RUN_ID, "nesting": _NESTING, "verify": {"items": _MET["items"], "late_rows": []}, "commit": _LANDED,
        "replies": {"gate": gate, "gate-stage": gate, "late-rows-read": {"late_rows": []}},
    }
    proc = subprocess.run(
        [node, "-"], input=HOST_GATE_ONCE_JS + _PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "LAUNCHER_FILE": payload_file(_launcher(root, reply).read_text(encoding="utf-8")), "CFG": json.dumps(cfg)},
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_launcher_starts_the_staged_twin_and_the_twin_adopts_the_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _stage(tmp_path, monkeypatch)
    out = _run(tmp_path, staged)
    run = out["result"]["runs"][0]
    assert run["status"] == "ok", run
    assert out["childResults"][0] == {"stage_pending": {"handle": staged["handle"]}}
    assert [c["scriptPath"] for c in out["topCalls"]] == [staged["script_path"].as_posix(), staged["twin"].as_posix()]
    assert run["result"].get("halted_by") is None, run["result"]
    assert run["result"]["rows"] == [r["id"] for r in staged["manifest"]["rows"]]


def test_no_child_calls_workflow_and_no_child_start_carries_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run(tmp_path, _stage(tmp_path, monkeypatch))
    assert out["childWorkflowCalls"] == []
    assert out["topCalls"] and all(c["argsUndefined"] for c in out["topCalls"])


def test_a_twin_with_one_inlined_byte_changed_halts_on_the_sha_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _stage(tmp_path, monkeypatch)
    twin_text = staged["twin"].read_text(encoding="utf-8")
    assert _SLOT not in twin_text
    flipped = "c" * 40
    assert flipped in twin_text
    staged["twin"].write_text(twin_text.replace(flipped, "c" * 39 + "d", 1), encoding="utf-8", newline="")
    out = _run(tmp_path, staged)
    reason = out["result"]["runs"][0]["result"]["halted_by"]["reason"]
    assert _SHA_MISMATCH in reason
    assert out["childWorkflowCalls"] == []


def test_the_emitted_script_holds_the_slot_once_and_the_twin_is_that_script_with_the_slot_filled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _stage(tmp_path, monkeypatch)
    assert staged["script"].count(_SLOT) == 1
    assert_twin_calls_no_workflow(staged["script"])
    twin_text = staged["twin"].read_text(encoding="utf-8")
    head, tail = staged["script"].split(_SLOT)
    assert twin_text.startswith(head) and twin_text.endswith(tail)


def test_writing_the_sidecar_twice_for_the_same_content_yields_the_same_handle_and_twin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _stage(tmp_path, monkeypatch)
    first = staged["twin"].read_bytes()
    again = reply_sidecar.write_reply(
        tmp_path, tmp_path / f"state/warp/{_RUN_ID}/manifest.json", staged["manifest"],
    )
    assert again == staged["handle"]
    assert staged["twin"].read_bytes() == first


def test_a_part_carrying_twin_adopts_its_parts_under_the_nested_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _stage(tmp_path, monkeypatch, bulk=9000)
    assert staged["twin"].stat().st_size < 524288
    assert list((tmp_path / "scratch/stage-readers").glob("*.js"))
    out = _run(tmp_path, staged)
    run = out["result"]["runs"][0]
    assert out["childWorkflowCalls"] == [], "the twin read its parts with workflow() inside a child workflow"
    assert run["result"].get("halted_by") is None, run["result"]
    assert run["status"] == "ok", run
    assert run["result"]["rows"] == [r["id"] for r in staged["manifest"]["rows"]]
    readers = [c for c in out["topCalls"] if "/scratch/stage-readers/" in c["scriptPath"] or c["scriptPath"].startswith("REPO/scratch/stage-readers/")]
    twin_starts = [c for c in out["topCalls"] if c["scriptPath"] == staged["twin"].as_posix()]
    assert readers and all(c["argsUndefined"] for c in readers)
    assert [c["argKeys"] for c in twin_starts] == [[], [nrc.STAGED_PART_TEXTS_ARG]]
    assert len(readers) == len(set(c["scriptPath"] for c in readers))


def test_a_part_whose_reader_text_is_corrupted_halts_by_name_and_the_twin_never_calls_workflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _stage(tmp_path, monkeypatch, bulk=9000)
    reader = sorted((tmp_path / "scratch/stage-readers").glob("*.js"))[0]
    text = reader.read_text(encoding="ascii")
    reader.write_text(text.replace("0", "1", 1) if "0" in text else text + " ", encoding="ascii", newline="")
    out = _run(tmp_path, staged)
    run = out["result"]["runs"][0]
    assert out["childWorkflowCalls"] == []
    assert "staged twin part does not match its handle" in run["result"]["halted_by"]["reason"], run


def test_a_part_carrying_twin_script_holds_no_workflow_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    staged = _stage(tmp_path, monkeypatch, bulk=9000)
    assert "workflow(" not in staged["twin"].read_text(encoding="utf-8")
