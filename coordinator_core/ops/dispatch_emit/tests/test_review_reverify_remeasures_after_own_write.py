"""A run whose fix leg edits an own path after the first review test-leg sample gets its review verdict on the post-fix bytes.

The whole composed ask script runs under node with every agent leg stubbed by label. `engineOp` routes
`review.reverify.sample` and `review.reverify.changed_since` to the real Python handlers over a tmp repo, and
`review.reverify.host_test_leg` is a stub that reads the file it measures: its first call rewrites the own
path to the fixed bytes after the sample was taken, and every call is green only on the fixed bytes."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.ops.dispatch_emit.tests._review_fixture import REVIEW_SIDECAR
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401
    WORKFLOW_FAKE_JS,
    readers_cfg,
    stage_reply,
    stage_root,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_PLAN = "docs/plans/2026-12-10-remeasure.md"
_SIZING = "state/sizings/x.yaml"
_TOKEN = "0123456789abcdef0123456789abcdef"
_RUN = "run-1"
_OWN = "pkg/mod.py"
_TEST_FILE = "pkg/tests/test_mod.py"
_TEST_NODE = f"{_TEST_FILE}::test_mod"
_STALE_BYTES = "def f():\n    return 1\n"
_FIXED_BYTES = "def f():\n    return 2\n"
_RESUME = {"run_id": "none", "plan": _PLAN, "blocking": ["R1"], "halt_sha": None, "remaining": {}, "unlanded": ["C2"]}
_MANIFEST = {
    "run_dir": "d", "plan_id": "p", "marker_path": "m", "head_sha": "c" * 40, "test_targets": [_TEST_FILE],
    "rows": [{
        "id": "C2", "brief_path": "b/C2.md", "agent_type": "coordinator:executor", "model": "opus",
        "writes": [_OWN], "wave": 0, "deps": [],
    }],
    "review_declared_paths": [_OWN, _TEST_FILE],
    "review_code_paths": [_OWN],
}
_LANDED = {"committed": True, "sha": "abc1234", "error": None, "refused": None}
_MET = {"items": [{"id": "R1", "status": "met", "wired": True}], "late_rows": []}
_PREP = {
    "prep": {"verdict": "single-reviewer-ok", "slices": [], "product_files": 1, "error": None, "foreign_claims": []},
    "review": None,
}
_TESTS_PASS = {"status": "pass", "tests_run": 1, "tests_passed": 1, "tests_failed": 0, "failing": [], "pre_existing": [], "sidecar_path": REVIEW_SIDECAR}
_FIX_DONE = {"status": "DONE", "paths": [_OWN], "reason": "ok", "needs_paths": []}
_STILL_RED_RECHECK = {
    "test": {
        "status_after": "fail", "failing": [_TEST_NODE], "pre_existing": [], "reverted": [],
        "failing_detail": [{"node_id": _TEST_NODE, "message": f"AssertionError in {_TEST_NODE}"}],
    },
    "slices": [],
}
_CARRIED = {"slice_id": "s1", "verdict": "PASS", "findings": 0, "applied": 0, "sidecar_path": REVIEW_SIDECAR}

_OP_BRIDGE_PY = """
import json, sys
from pathlib import Path
from coordinator_core.ops.dispatch_emit import reverify_sample as rs
op, params, root = sys.argv[1], json.loads(sys.argv[2]), Path(sys.argv[3])
handler = {rs.SAMPLE_OP: rs._sample_handler, rs.CHANGED_SINCE_OP: rs._changed_since_handler}[op]
print(json.dumps(handler(params, root)))
"""

_NODE_PROGRAM = WORKFLOW_FAKE_JS + r"""
const { spawnSync } = require('child_process');
const src = fs.readFileSync(process.env.SRC_FILE, 'utf8').replace(/^export const meta/m, 'const meta');
const cfg = JSON.parse(process.env.CFG);
const workflow = makeWorkflow(cfg);
const calls = [];
const ops = [];
const legs = [];
const own = require('path').join(cfg.repo, cfg.own);
const agent = async (prompt, opts) => {
  const label = opts && opts.label;
  calls.push({ label, prompt: String(prompt) });
  if (label === 'halt-commit' || label === 'commit') return cfg.commit;
  if (label === 'verify') return cfg.verify;
  if (cfg.replies[label] !== undefined) return cfg.replies[label];
  return {};
};
const hostLeg = () => {
  const seen = fs.readFileSync(own, 'utf8');
  legs.push(seen);
  if (legs.length === 1) fs.writeFileSync(own, cfg.fixed_bytes);
  const green = !cfg.still_red && seen === cfg.fixed_bytes;
  const failing = green ? [] : [cfg.test_node];
  return {
    edited: [], failing, failing_detail: failing.map((id) => ({ node_id: id, message: 'AssertionError in ' + id })),
    reverted: [], tests_run: 1, status_before: green ? 'pass' : 'fail', status_after: green ? 'pass' : 'fail',
    not_run: [], pre_existing: [], passed_alone: [], passed_at_base: [],
  };
};
const engineOp = async (op, params) => {
  ops.push({ op, params });
  if (op === 'dispatch.ask_gate') return cfg.gate;
  if (op === 'review.reverify.host_test_leg') return hostLeg();
  if (op === 'review.reverify.sample' || op === 'review.reverify.changed_since') {
    const out = spawnSync(cfg.python, ['-c', cfg.bridge, op, JSON.stringify(params), cfg.repo],
      { encoding: 'utf8', env: { ...process.env, PYTHONPATH: cfg.pythonpath } });
    if (out.status !== 0) throw new Error(out.stderr);
    return JSON.parse(out.stdout);
  }
  return {};
};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const run = new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'workflow', 'engineOp', src);
run({ runToken: cfg.token }, agent, async (xs) => Promise.all(xs.map((f) => f())), async () => ({}), () => {}, workflow, engineOp)
  .then((result) => console.log(JSON.stringify({ calls, ops, legs, result })))
  .catch((e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


@pytest.fixture
def tmp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "pkg" / "tests").mkdir(parents=True)
    (repo / _OWN).write_text(_STALE_BYTES, encoding="utf-8")
    (repo / _TEST_FILE).write_text("from pkg.mod import f\n\n\ndef test_mod():\n    assert f() == 2\n", encoding="utf-8")
    run_dir = record_dir(repo, _RUN)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "manifest.json").write_text(json.dumps(_MANIFEST), encoding="utf-8")
    return repo


def _script(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id=_RUN, session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs", in_run_commit=True, **REVIEW_KW,
    )


def _drive(script: str, repo: Path, *, still_red: bool = False) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    gate_reply = {
        "arm": "m_plus", "halt": None, "baton": None, "resume_ledger": _RESUME,
        "tshirt": "M", "route": "spec-dispatch", "stage_reply": stage_reply(_MANIFEST),
        "resume_phases": {"verdicts": {"review": {"wave": [_CARRIED]}}},
    }
    cfg = {
        "gate": {**gate_reply, "run_id": _RUN}, "token": _TOKEN, "verify": _MET, "commit": _LANDED, **readers_cfg(),
        "replies": {
            "gate": gate_reply, "gate-stage": gate_reply, "work:C2": "DONE: C2 wrote code",
            "review:coordinator:code-reviewer": _PREP, "verify-tests": _TESTS_PASS,
            **({"halt-fix": _FIX_DONE, "halt-reverify": _STILL_RED_RECHECK} if still_red else {}),
        },
        "repo": str(repo), "own": _OWN, "python": sys.executable, "bridge": _OP_BRIDGE_PY,
        "pythonpath": str(Path(__file__).resolve().parents[4]), "test_node": _TEST_NODE,
        "fixed_bytes": _FIXED_BYTES, "still_red": still_red,
    }
    proc = subprocess.run(
        [node, "-"], input=_NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=120,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _op_names(out: dict) -> list[str]:
    return [o["op"] for o in out["ops"] if o["op"].startswith("review.reverify.")]


def test_a_fix_leg_write_after_the_first_sample_is_re_measured_and_the_verdict_is_on_the_post_fix_bytes(monkeypatch, tmp_repo):
    out = _drive(_script(monkeypatch), tmp_repo)
    res = out["result"]

    assert res["halted_by"] is None, res["halted_by"]
    assert out["legs"] == [_STALE_BYTES, _FIXED_BYTES]
    ops = _op_names(out)
    assert ops.count("review.reverify.host_test_leg") == 2
    assert ops.index("review.reverify.sample") < ops.index("review.reverify.host_test_leg") < ops.index("review.reverify.changed_since")
    assert "halt-fix" not in [c["label"] for c in out["calls"]]
    assert res["commit"]["committed"] is True


def test_a_red_that_persists_on_the_post_fix_bytes_still_halts_review_blocked_naming_the_node(monkeypatch, tmp_repo):
    out = _drive(_script(monkeypatch), tmp_repo, still_red=True)
    halted = out["result"]["halted_by"]

    assert out["legs"][-1] == _FIXED_BYTES and len(out["legs"]) >= 2
    assert halted["halted"] == "review_blocked", halted
    assert _TEST_NODE in json.dumps(halted)
    assert out["result"]["commit"] is None
