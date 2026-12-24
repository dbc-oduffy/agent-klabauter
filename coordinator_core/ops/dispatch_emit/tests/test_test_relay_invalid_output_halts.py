"""A test relay whose StructuredOutput is invalid ends the composed ask script in a durable test_relay_invalid halt
naming the relay leg, never in the zero-test tests_not_run reading. The whole composed script runs under node with
the test-runner legs stubbed to reject."""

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

HALT_TEST_RELAY_INVALID = getattr(ask_compose, "HALT_TEST_RELAY_INVALID", "test_relay_invalid")
HALT_TESTS_NOT_RUN = ask_compose.HALT_TESTS_NOT_RUN
VERIFY_TESTS_LABEL = ask_compose.VERIFY_TESTS_LABEL
HOST_LEG_OP = "review.reverify.host_test_leg"

_INVALID = "StructuredReplyInvalid: Expecting ',' delimiter: line 1 column 40"
_USAGE_LIMIT = "You've hit your usage limit, resets 3am (America/Los_Angeles)"
_TESTED = {**_floor._MANIFEST, "test_targets": ["tests/test_x.py"]}
_UNTESTED = _floor._MANIFEST
_PASS = {"status": "pass", "tests_run": 1, "tests_failed": 0, "summary": "ok"}
_HOST_FAIL = {
    "edited": [], "failing": [], "failing_detail": [], "reverted": [], "tests_run": 1, "status_before": "fail",
}
_HOST_PASS = {**_HOST_FAIL, "status_before": "pass", "status_after": "pass"}

_NODE_PROGRAM = WORKFLOW_FAKE_JS + r"""
const src = require('fs').readFileSync(process.env.SRC_FILE, 'utf8').replace(/^export const meta/m, 'const meta');
const cfg = JSON.parse(process.env.CFG);
const workflow = makeWorkflow(cfg);
const calls = [];
const opCalls = [];
let engineOn = false;
if (cfg.hostLeg !== undefined) {
  const fn = async (op) => {
    opCalls.push(op);
    if (op !== cfg.hostOp) throw new Error('no engine op in this replay: ' + op);
    engineOn = false;
    if (cfg.hostLeg && cfg.hostLeg.__reject) throw new Error(cfg.hostLeg.__reject);
    return cfg.hostLeg;
  };
  Object.defineProperty(globalThis, 'engineOp', { configurable: true, get: () => (engineOn ? fn : undefined) });
}
const agent = async (prompt, opts) => {
  const raw = opts && opts.label;
  const isReverify = String(raw).startsWith('review:') && String(raw).includes('test-runner');
  const label = isReverify ? 'reverify' : raw;
  calls.push({ label: raw, prompt: String(prompt) });
  if (String(raw).startsWith('review:') && !(cfg.reject && cfg.reject[label] !== undefined)) engineOn = true;
  if (cfg.reject && cfg.reject[label] !== undefined) throw new Error(cfg.reject[label]);
  if (label === 'halt-commit' || label === 'commit') return cfg.commit;
  if (label === 'verify') return cfg.verify;
  if (cfg.replies[label] !== undefined) return cfg.replies[label];
  return {};
};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const run = new AsyncFunction('args', 'agent', 'parallel', 'pipeline', 'phase', 'workflow', src);
run({ runToken: cfg.token }, agent, async (xs) => Promise.all(xs.map((f) => f())), async () => ({}), () => {}, workflow)
  .then((result) => console.log(JSON.stringify({ calls, opCalls, result })))
  .catch((e) => { console.error(String((e && e.stack) || e)); process.exit(1); });
"""


def _replay(monkeypatch, *, manifest, reject=None, host=None, verify_tests=None, reverify=None) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    gate_reply = {
        "arm": "m_plus", "halt": None, "baton": None, "resume_ledger": _floor._RESUME,
        "tshirt": "M", "route": "spec-dispatch", "stage_reply": stage_reply(manifest),
        "resume_phases": {"verdicts": {"review": {"wave": [_floor._CARRIED]}}},
    }
    monkeypatch.setattr(
        ask_compose, "compose_time_gate_reply",
        lambda *_a, **_k: {**gate_reply, "run_id": "run-1", "sizing_path": _floor._SIZING},
    )
    script = _floor._script(monkeypatch, manifest=manifest, resume_phases=gate_reply["resume_phases"])
    replies = {
        "gate": gate_reply, "gate-stage": gate_reply, "work:C2": "DONE: C2 wrote docs",
        "review:coordinator:code-reviewer": _floor._prep(1), "reverify": reverify or _floor._GREEN_REVERIFY,
        VERIFY_TESTS_LABEL: verify_tests or _PASS,
    }
    cfg = {
        "token": _floor._TOKEN, "verify": _floor._MET, "commit": _floor._LANDED, **readers_cfg(),
        "replies": replies, "reject": reject or {},
        "hostOp": HOST_LEG_OP, **({"hostLeg": host} if host is not None else {}),
    }
    proc = subprocess.run(
        [node, "-"], input=_NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    seen = [c["label"] for c in out["calls"] if str(c["label"]).startswith("review:") and "test-runner" in str(c["label"])]
    out["reverify_label"] = seen[0] if seen else None
    return out


def _assert_relay_halt(out: dict, leg: str) -> None:
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == HALT_TEST_RELAY_INVALID, halted
    assert leg in halted["reason"] and "StructuredReplyInvalid" in halted["reason"], halted["reason"]
    action = halted["next_action"]
    assert action["kind"] == "refire" and action["resume"]["halted"] == HALT_TEST_RELAY_INVALID, action
    assert action["detail"].startswith("Re-run the test leg"), action["detail"]
    reverify = (out["result"].get("review") or {}).get("reverify") or {}
    assert reverify.get("tests_not_run") is not True


def test_verify_tests_relay_invalid_output_halts_test_relay_invalid(monkeypatch):
    out = _replay(monkeypatch, manifest=_TESTED, reject={VERIFY_TESTS_LABEL: _INVALID})
    assert VERIFY_TESTS_LABEL in [c["label"] for c in out["calls"]]
    _assert_relay_halt(out, VERIFY_TESTS_LABEL)


def test_review_reverify_relay_invalid_output_halts_test_relay_invalid(monkeypatch):
    out = _replay(monkeypatch, manifest=_UNTESTED, reject={"reverify": _INVALID}, host=_HOST_FAIL)
    assert HOST_LEG_OP in out["opCalls"]
    _assert_relay_halt(out, out["reverify_label"])


def test_review_reverify_host_leg_rejection_halts_test_relay_invalid(monkeypatch):
    out = _replay(monkeypatch, manifest=_UNTESTED, host={"__reject": _INVALID})
    assert HOST_LEG_OP in out["opCalls"]
    _assert_relay_halt(out, HOST_LEG_OP)


def test_a_usage_limit_rejection_keeps_the_usage_limit_halt(monkeypatch):
    out = _replay(monkeypatch, manifest=_TESTED, reject={VERIFY_TESTS_LABEL: _USAGE_LIMIT})
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == ask_compose.HALT_USAGE_LIMIT, halted


def test_no_test_targets_and_no_relay_failure_still_halts_tests_not_run(monkeypatch):
    out = _replay(
        monkeypatch, manifest=_UNTESTED, host={**_HOST_FAIL, "tests_run": 0, "status_before": "indeterminate"},
        reverify={"edited": [], "failing": [], "failing_detail": [], "reverted": [], "status_before": "indeterminate"},
    )
    halted = out["result"]["halted_by"]
    assert halted is not None and halted["halted"] == HALT_TESTS_NOT_RUN, halted
