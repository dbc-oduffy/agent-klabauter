"""A plan-blitz ready entry whose readyOpReply carries a verifiable manifest handle is adopted with no stage
leg; one with no reply and no error composes the one `blitz-stage-read` leg (it stages, because readyOp never
ran) and reaches execute; a reply with neither a handle nor a refusal halts as not whole; a readyOpError
still halts. The composed script runs under node with every agent leg stubbed by label."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import OP_ASK_STAGE
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401
    _GATE_SLOT,
    _ROOT,
    WORKFLOW_FAKE_JS,
    reader_file,
    readers_cfg,
    stage_reply,
    stage_root,
)
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_PLAN = "docs/plans/2026-10-16-ready.md"
_SIZING = "state/sizings/x.yaml"
_TOKEN = "0123456789abcdef0123456789abcdef"
_ROW = {
    "id": "C1", "brief_path": "b/C1.md", "agent_type": "coordinator:executor", "model": "opus",
    "writes": ["a.py"], "wave": 0, "deps": [],
}
_DISK = {
    "run_dir": "d", "plan_id": "p", "rows": [_ROW], "review_declared_paths": ["a.py"],
    "test_targets": ["t.py"], "marker_path": "m", "head_sha": "d" * 40,
}
_LANDED = {"committed": True, "sha": "abc1234", "error": None, "refused": None}
_GATE = {"arm": "m_plus", "halt": None, "baton": None, "tshirt": "M", "route": "spec-dispatch"}

_ABSOLUTE_READER_FAKE_JS = WORKFLOW_FAKE_JS.replace(
    "if (!p.startsWith('REPO/')) throw new Error('Workflow script file not found: ' + p);",
    "const q = p.replace(/\\\\/g, '/'); const r = cfg.root.replace(/\\\\/g, '/') + '/';"
    " if (!q.startsWith(r)) throw new Error('Workflow script file not found: ' + p);",
).replace("fs.readFileSync(cfg.root + '/' + p.slice(5), 'utf8')", "fs.readFileSync(q, 'utf8')")

_NODE_PROGRAM = _ABSOLUTE_READER_FAKE_JS + r"""
const src = require('fs').readFileSync(process.env.SRC_FILE, 'utf8').replace(/^export const meta/m, 'const meta');
const cfg = JSON.parse(process.env.CFG);
const workflow = makeWorkflow(cfg);
const calls = [];
const agent = async (prompt, opts) => {
  const label = opts && opts.label;
  calls.push({ label, prompt: String(prompt) });
  if (label === 'halt-commit' || label === 'commit') return cfg.commit;
  if (cfg.replies[label] !== undefined) return cfg.replies[label];
  if (label === 'blitz-stage-read') return cfg.read;
  return {};
};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const run = new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'workflow', src);
run({ runToken: cfg.token }, agent, async (xs) => Promise.all(xs.map((f) => f())), async () => ({}), () => {}, workflow)
  .then((result) => console.log(JSON.stringify({ calls, result, workflowCalls })))
  .catch((e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


def _blitz_fn(ready: dict) -> str:
    return f"  async function planBlitz(args) {{\n    return {{ ready: [{json.dumps(ready)}] }};\n  }}"


@pytest.fixture(autouse=True)
def _repo_root(stage_root):
    """The temp repo root every `_script` composes against: the test's tmp_path with a `.git` dir under it."""
    (stage_root / ".git").mkdir(exist_ok=True)
    return stage_root


def _script(monkeypatch, ready: dict) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "compose_time_gate_reply", lambda *a, **k: {_GATE_SLOT: True})
    return compose_ask_script(
        repo_root=str(_ROOT[0]), prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_blitz_fn(ready), ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs", in_run_commit=True, **REVIEW_KW,
    )


def _run(script: str, *, read=None, tamper=None) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    read = {"stage_reply": stage_reply(_DISK)} if read is None else read
    cfg = {
        "token": _TOKEN, "commit": _LANDED, **readers_cfg(),
        "replies": {"gate": _GATE, "gate-stage": _GATE},
        "read": read,
    }
    if tamper is not None:
        tamper()
    script = script.replace(json.dumps({_GATE_SLOT: True}, separators=(",", ":")), json.dumps({**_GATE, "run_id": "run-1"}, separators=(",", ":")))
    proc = subprocess.run(
        [node, "-"], input=_NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _labels(out: dict) -> list[str]:
    return [c["label"] for c in out["calls"]]


def _past_stage(out: dict) -> bool:
    """The run adopted the manifest and left the stage fold: any later halt is the stubbed review wave's."""
    halt = out["result"]["halted_by"]
    return halt is None or "manifest" not in json.dumps(halt) and "stage" not in str(halt.get("reason", ""))


def test_the_emitted_script_parses_as_the_workflow_runner_parses_it(monkeypatch):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    program = (
        "const src = require('fs').readFileSync(process.env.SRC_FILE, 'utf8').replace(/^export const meta/m, 'const meta');"
        "new (Object.getPrototypeOf(async function () {}).constructor)("
        "'args', 'agent', 'parallel', 'pipeline', 'phase', src);"
    )
    proc = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, encoding="utf-8",
        env={**os.environ, "SRC_FILE": payload_file(_script(monkeypatch, {"planPath": _PLAN}))}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr


_RETIRED = {"ready-restage", "manifest-read", "ledger-restage", "run-base"}


def test_a_ready_entry_without_readyop_reply_is_staged_by_the_one_leg_and_its_reader_reaches_execute(monkeypatch):
    out = _run(_script(monkeypatch, {"planPath": _PLAN}))
    labels = _labels(out)
    assert labels.count("blitz-stage-read") == 1, labels
    leg = next(c for c in out["calls"] if c["label"] == "blitz-stage-read")
    assert OP_ASK_STAGE in leg["prompt"] and _PLAN in leg["prompt"]
    assert "manifest.json" not in leg["prompt"]
    assert len(out["workflowCalls"]) == 1
    assert not _RETIRED & set(labels)
    assert _past_stage(out), out["result"]["halted_by"]


def test_a_ready_entry_carrying_a_verifiable_readyop_reply_composes_no_stage_leg(monkeypatch):
    out = _run(_script(monkeypatch, {"planPath": _PLAN, "readyOpReply": stage_reply(_DISK)}))
    assert "blitz-stage-read" not in _labels(out)
    assert len(out["workflowCalls"]) == 1
    assert not _RETIRED & set(_labels(out))
    assert _past_stage(out), out["result"]["halted_by"]


def test_a_readyop_reply_with_neither_a_handle_nor_a_refusal_rereads_once_then_halts_as_not_whole(monkeypatch):
    trimmed = {"rows": [{"id": "C1", "wave": 0, "deps": []}]}
    out = _run(_script(monkeypatch, {"planPath": _PLAN, "readyOpReply": trimmed}), read={"stage_reply": None})
    assert _labels(out).count("blitz-stage-read") == 1 and out["workflowCalls"] == []
    assert out["result"]["halted_by"]["reason"] == "stage manifest relay is not whole: manifest_handle"


def test_a_readyop_reply_whose_sidecar_does_not_match_its_handle_halts(monkeypatch):
    reply = stage_reply(_DISK)
    script = _script(monkeypatch, {"planPath": _PLAN, "readyOpReply": reply})
    out = _run(script, tamper=lambda: reader_file(reply["manifest_handle"]).write_text('return "{}";\n', encoding="ascii"))
    assert out["result"]["halted_by"]["reason"].startswith("stage reply sidecar does not match its handle:")
    assert "blitz-stage-read" not in _labels(out)


def test_plan_blitz_did_not_run_error_is_staged_by_the_one_leg(monkeypatch):
    err = "ready op did not run on the leg that made the ready call"
    out = _run(_script(monkeypatch, {"planPath": _PLAN, "readyOpError": err}))
    leg = next(c for c in out["calls"] if c["label"] == "blitz-stage-read")
    assert _labels(out).count("blitz-stage-read") == 1 and OP_ASK_STAGE in leg["prompt"]
    assert _past_stage(out), out["result"]["halted_by"]


def test_a_ready_entry_carrying_readyop_error_still_halts_without_the_leg(monkeypatch):
    out = _run(_script(monkeypatch, {"planPath": _PLAN, "readyOpError": "boom"}))
    assert "blitz-stage-read" not in _labels(out)
    assert out["result"]["halted_by"]["kind"] == "refusal"
    assert "stage refused: boom" in out["result"]["halted_by"]["reason"]


_OWED_ERR = "the spine derives zero dispatchable rows; owed by the EM: C9 (send the memo)"
_EM_OWED = {"plan": _PLAN, "rows": [{"id": "C9", "detail": "send the memo", "discharge": "coordinator-invoke x"}], "waiting": []}


def test_a_zero_rows_readyop_error_halts_carrying_the_real_reason(monkeypatch):
    reply = {"error": _OWED_ERR, "owed_em_ids": ["C9"], "owed_plan": _PLAN, "em_owed": _EM_OWED}
    out = _run(_script(monkeypatch, {"planPath": _PLAN, "readyOpError": _OWED_ERR}), read={"stage_reply": reply})
    halt = out["result"]["halted_by"]
    assert halt["kind"] == "refusal"
    assert _OWED_ERR in halt["reason"]
    assert "no folded stage manifest" not in halt["reason"]
    assert _labels(out).count("blitz-stage-read") == 1
    assert halt["em_owed"] == _EM_OWED


def test_an_owed_by_the_em_readyop_error_with_a_stage_leg_that_returns_nothing_keeps_the_reason(monkeypatch):
    out = _run(_script(monkeypatch, {"planPath": _PLAN, "readyOpError": _OWED_ERR}), read={"stage_reply": None})
    halt = out["result"]["halted_by"]
    assert halt["kind"] == "refusal" and _OWED_ERR in halt["reason"]
    assert "no stage manifest on disk" not in halt["reason"]
    assert _labels(out).count("blitz-stage-read") == 1


def test_an_owed_by_the_em_readyop_reply_without_em_owed_reads_the_typed_stage_reply(monkeypatch):
    reply = {"error": _OWED_ERR, "owed_em_ids": ["C9"], "owed_plan": _PLAN, "em_owed": _EM_OWED}
    ready = {"planPath": _PLAN, "readyOpReply": {"error": _OWED_ERR}}
    out = _run(_script(monkeypatch, ready), read={"stage_reply": reply})
    assert _labels(out).count("blitz-stage-read") == 1
    assert out["result"]["halted_by"]["em_owed"] == _EM_OWED
    kept = _run(_script(monkeypatch, ready), read={"stage_reply": None})["result"]["halted_by"]
    assert _OWED_ERR in kept["reason"]


def test_a_readyop_reply_error_that_is_not_owed_by_the_em_halts_without_the_leg(monkeypatch):
    out = _run(_script(monkeypatch, {"planPath": _PLAN, "readyOpReply": {"error": "stage broke"}}))
    assert "blitz-stage-read" not in _labels(out)
    assert "stage broke" in out["result"]["halted_by"]["reason"]


def test_a_refused_stage_in_the_leg_halts_naming_it(monkeypatch):
    out = _run(_script(monkeypatch, {"planPath": _PLAN}), read={"stage_reply": {"error": "stage broke"}})
    assert out["result"]["halted_by"]["kind"] == "refusal"
    assert "stage broke" in out["result"]["halted_by"]["reason"]
    assert "C1" not in _labels(out)


def test_a_stage_leg_that_returns_no_reply_halts_naming_the_manifest_path(monkeypatch):
    out = _run(_script(monkeypatch, {"planPath": _PLAN}), read={"stage_reply": None})
    assert out["result"]["halted_by"]["reason"].startswith("no stage manifest on disk: ")


def test_a_not_whole_staged_manifest_halts_naming_the_field(monkeypatch):
    out = _run(
        _script(monkeypatch, {"planPath": _PLAN}), read={"stage_reply": stage_reply({**_DISK, "head_sha": None})}
    )
    assert out["result"]["halted_by"]["reason"] == "stage manifest relay is not whole: head_sha"


def test_the_leg_composes_only_in_the_plan_blitz_arm_behind_the_readyop_did_not_run_predicate(monkeypatch):
    script = "".join(_script(monkeypatch, {"planPath": _PLAN}).split())
    # Whitespace is stripped from both sides: the composed script may be emitted compacted.
    # Arms share the label: every stage-read agent call carries it; only one is `_blitzStageRead`.
    assert script.count("{label:'blitz-stage-read'") >= 2
    assert script.count("const_blitzStageRead") == 1
    assert script.count("await_blitzStageRead()") >= 2
    assert script.count("_stageRecover=async") + script.count("_stageRecover=") >= 1
    read_at = script.index("const_blitzStageRead")
    assert read_at < script.index("_stageRecovered=true;", read_at) < script.index("await_adoptStageReply(_r.stage_reply)", read_at)
    for entry in ("_ready", "_reready"):
        reread = f"elseif({entry}.readyOpReply!=null){{const_pd=_diskHalt;await_blitzStageRead();"
        assert reread in script
        assert "_relayGap='manifest_handle'" in script[script.index(reread):][:400]
        # The one shared regex is spelled by two sites (here and `_adoptReadyError`), so the composer hoists it to a const.
        hoisted = re.search(r"const(_RX\d+)=/didnotrun\|owedbytheEM/;", script)
        assert hoisted is not None
        # `String` itself may be shared under a short const.
        to_text = re.search(rf"elseif\({entry}\.readyOpError==null\|\|{re.escape(hoisted.group(1))}\.test\(([\w$]+)\({entry}\.readyOpError\)\)\)", script)
        assert to_text is not None
        assert to_text.group(1) == "String" or f"const{to_text.group(1)}=String;" in script
        assert f"!{hoisted.group(1)}.test(_re)" in script
    assert script.index("const_blitzStageRead") < script.index("await_blitzStageRead()")
