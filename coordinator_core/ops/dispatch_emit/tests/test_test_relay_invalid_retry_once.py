"""A test relay leg whose structured reply is invalid is re-dispatched exactly once with the same scope and head; a
second invalid halts test_relay_invalid naming both attempts; an engine refusal is never retried. The whole composed
ask script runs under node with the test-runner legs stubbed per call."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_ledger_resume_review_floor as _floor
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_ledger_resume_review_floor import _unlanded_c2  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401
    WORKFLOW_FAKE_JS,
    readers_cfg,
    stage_reply,
    stage_root,
)
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

HALT_TEST_RELAY_INVALID = ask_compose.HALT_TEST_RELAY_INVALID
VERIFY_TESTS_LABEL = ask_compose.VERIFY_TESTS_LABEL

_INVALID = "StructuredReplyInvalid: Expecting ',' delimiter: line 1 column 40"
_INVALID_2 = "StructuredReplyInvalid: Unexpected token } in JSON at position 7"
_REFUSAL = json.dumps({"jsonrpc": "2.0", "error": {"code": -32000, "message": "engine refused the test leg"}})
_TESTED = {**_floor._MANIFEST, "test_targets": ["tests/test_x.py"]}
_PASS = {"status": "pass", "tests_run": 1, "tests_failed": 0, "summary": "ok"}
_FAIL = {"status": "fail", "tests_run": 3, "tests_failed": 1, "summary": "1 failed"}

_NODE_PROGRAM = WORKFLOW_FAKE_JS + r"""
const src = require('fs').readFileSync(process.env.SRC_FILE, 'utf8').replace(/^export const meta/m, 'const meta');
const cfg = JSON.parse(process.env.CFG);
const workflow = makeWorkflow(cfg);
const calls = [];
const seqIdx = {};
const agent = async (prompt, opts) => {
  const raw = opts && opts.label;
  const isReverify = String(raw).startsWith('review:') && String(raw).includes('test-runner');
  const label = isReverify ? 'reverify' : raw;
  calls.push({ label: raw, prompt: String(prompt) });
  const seq = cfg.sequence && cfg.sequence[label];
  if (seq) {
    const i = seqIdx[label] = (seqIdx[label] ?? -1) + 1;
    const step = seq[Math.min(i, seq.length - 1)];
    if (step && step.__reject !== undefined) throw new Error(step.__reject);
    return step;
  }
  if (label === 'halt-commit' || label === 'commit') return cfg.commit;
  if (label === 'verify') return cfg.verify;
  if (cfg.replies[label] !== undefined) return cfg.replies[label];
  return {};
};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const run = new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'workflow', src);
run({ runToken: cfg.token }, agent, async (xs) => Promise.all(xs.map((f) => f())), async () => ({}), () => {}, workflow)
  .then((result) => console.log(JSON.stringify({ calls, result })))
  .catch((e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""

_HELPER_PROGRAM = r"""
const src = process.env.HELPER_SRC;
const mk = new Function('log', '_USAGE_LIMIT_RE', src + '\n' + process.env.RPC_SRC + '\nreturn _relayRetryOnce;');
const relay = mk(() => {}, /usage limit/i);
(async () => {
  let scope = ['a'];
  let n = 0;
  const run = async () => { n++; scope = ['changed']; throw new Error(process.env.INVALID); };
  const out = {};
  try { await relay('verify-tests', run, () => ({ targets: scope })); } catch (e) { out.msg = e.message; out.name = e.name; }
  out.calls = n;
  console.log(JSON.stringify(out));
})();
"""


def _replay(monkeypatch, *, sequence) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    gate_reply = {
        "arm": "m_plus", "halt": None, "baton": None, "resume_ledger": _floor._RESUME,
        "tshirt": "M", "route": "spec-dispatch", "stage_reply": stage_reply(_TESTED),
        "resume_phases": {"verdicts": {"review": {"wave": [_floor._CARRIED]}}},
    }
    monkeypatch.setattr(ask_compose, "compose_time_gate_reply", lambda *_a, **_k: {**gate_reply, "run_id": "run-1", "sizing_path": _floor._SIZING})
    script = _floor._script(monkeypatch, manifest=_TESTED, resume_phases=gate_reply["resume_phases"])
    replies = {
        "gate": gate_reply, "gate-stage": gate_reply, "work:C2": "DONE: C2 wrote docs",
        "review:coordinator:code-reviewer": _floor._prep(1), "reverify": _floor._GREEN_REVERIFY,
    }
    cfg = {
        "token": _floor._TOKEN, "verify": _floor._MET, "commit": _floor._LANDED, **readers_cfg(),
        "replies": replies, "reject": {}, "sequence": sequence,
    }
    proc = subprocess.run(
        [node, "-"], input=_NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _legs(out: dict, label: str) -> list[dict]:
    return [c for c in out["calls"] if c["label"] == label]


def test_invalid_then_valid_yields_the_verdict_and_no_halt(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [{"__reject": _INVALID}, _PASS]})
    legs = _legs(out, VERIFY_TESTS_LABEL)
    assert len(legs) == 2
    assert legs[0]["prompt"] == legs[1]["prompt"], "the retry is the same leg: identical argv, scope and head"
    halted = out["result"]["halted_by"]
    assert halted is None or halted["halted"] != HALT_TEST_RELAY_INVALID, halted


def test_invalid_twice_halts_naming_both_attempts(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [{"__reject": _INVALID}, {"__reject": _INVALID_2}, _PASS]})
    assert len(_legs(out, VERIFY_TESTS_LABEL)) == 2, "no third attempt"
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == HALT_TEST_RELAY_INVALID, halted
    reason = halted["reason"]
    assert "attempt 1 of 2" in reason and "attempt 2 of 2" in reason, reason
    assert "Expecting" in reason and "Unexpected token" in reason, reason


def test_engine_refusal_halts_once_without_retry(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [{"__reject": _REFUSAL}, _PASS]})
    assert len(_legs(out, VERIFY_TESTS_LABEL)) == 1
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == HALT_TEST_RELAY_INVALID, halted
    assert "refused by the engine" in halted["reason"], halted["reason"]


def test_a_failing_valid_verdict_is_never_a_relay_halt(monkeypatch):
    out = _replay(monkeypatch, sequence={VERIFY_TESTS_LABEL: [_FAIL]})
    assert len(_legs(out, VERIFY_TESTS_LABEL)) == 1
    halted = out["result"]["halted_by"]
    assert halted is None or halted["halted"] != HALT_TEST_RELAY_INVALID, halted


def test_review_reverify_invalid_then_valid_retries_once(monkeypatch):
    out = _replay(monkeypatch, sequence={"reverify": [{"__reject": _INVALID}, _floor._GREEN_REVERIFY]})
    reverify = [c for c in out["calls"] if str(c["label"]).startswith("review:") and "test-runner" in str(c["label"])]
    assert len(reverify) == 2 and reverify[0]["prompt"] == reverify[1]["prompt"]
    halted = out["result"]["halted_by"]
    assert halted is None or halted["halted"] != HALT_TEST_RELAY_INVALID, halted


def test_review_reverify_invalid_twice_halts_naming_both_attempts(monkeypatch):
    out = _replay(monkeypatch, sequence={"reverify": [{"__reject": _INVALID}, {"__reject": _INVALID_2}]})
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == HALT_TEST_RELAY_INVALID, halted
    assert "attempt 1 of 2" in halted["reason"] and "attempt 2 of 2" in halted["reason"], halted["reason"]


def test_a_retry_with_changed_scope_or_head_is_refused():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    js = ask_compose.TEST_RELAY_RECORD_JS
    start = js.index("  async function _relayRetryOnce")
    from coordinator_core.ops.dispatch_emit.wake_digest import STRUCTURED_REPLY_FAILURE_HELPER_JS

    proc = subprocess.run(
        [node, "-e", _HELPER_PROGRAM],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
        env={**os.environ, "HELPER_SRC": js[start:], "RPC_SRC": STRUCTURED_REPLY_FAILURE_HELPER_JS, "INVALID": _INVALID},
        **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out["calls"] == 1, "the changed-scope retry is never dispatched"
    assert "retry refused" in out["msg"] and "Expecting" in out["msg"] and out["name"] == "StructuredReplyInvalid", out


def test_join_code_lines_joins_statement_runs_and_keeps_literals_comments_and_brace_breaks():
    joined = ask_compose._join_code_lines("function f(){\nconst a=1;\n// c\nconst b=2;\n}\nconst s=`x\ny`;\nlet z=[\n1,\n2];\n")
    assert joined == "function f(){const a=1;\n// c\nconst b=2;}\nconst s=`x\ny`;let z=[\n1,2];"
    assert ask_compose._join_code_lines("const a=1;\n") == "const a=1;"
    assert ask_compose._join_code_lines("a}\nb") == "a}\nb", "a newline after `}` is kept for ASI"


def test_alias_code_idioms_rewrites_code_and_leaves_a_literal_that_spells_an_idiom():
    script = (
        "const x=1;\n" + ask_compose.ASK_MANIFEST_MARKER + "\n"
        "const a=Array.isArray(q)?q:[];\nconst b=JSON.stringify(a);\nconst t='JSON.stringify(a)';\nif(typeof y.k==='string'){}\n"
        "if(typeof y==='string'){}\n"
    )
    out = ask_compose._alias_code_idioms(script)
    decl_at, marker_at = out.index("const _ZL="), out.index(ask_compose.ASK_MANIFEST_MARKER)
    assert decl_at < marker_at, "each alias is declared ahead of the manifest marker"
    assert "const a=_ZL(q);" in out and "const b=_ZJ(a);" in out and "if(_ZV(y.k,'string')){}" in out
    assert "if(typeof y==='string'){}" in out, "a bare identifier keeps its typeof: it may be undeclared"
    assert "const t='JSON.stringify(a)';" in out, "a string literal is never rewritten"
    assert ask_compose._alias_code_idioms("const a=Array.isArray(q)?q:[];") == "const a=Array.isArray(q)?q:[];", "no marker, no rewrite"
    assert ask_compose._alias_code_idioms(out) == out, "already-aliased script is left alone"
