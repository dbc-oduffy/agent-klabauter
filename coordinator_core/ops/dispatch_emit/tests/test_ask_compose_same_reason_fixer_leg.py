"""A resume_ledger leg of action `fixer` runs one executor leg per in-repo row carrying its remaining lines
(uncapped), then the verify leg once; a still-unmet row halts `same_reason_rehalt`
naming the owner route and advising no refire. The composed script runs under node with agent legs stubbed."""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose
from coordinator_core.ops.dispatch_emit.ask_compose import LEG_FIXER, compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import (
    RESUME_LEDGER_LEG_FIELD,
    SAME_REASON_REHALT,
)
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_stage_handle import (  # noqa: F401
    WORKFLOW_FAKE_JS,
    readers_cfg,
    stage_reply,
    stage_root,
)
from coordinator_core.ops.dispatch_emit.tests._node_support import payload_file
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_PLAN = "docs/plans/2026-10-18-landed.md"
_SIZING = "state/sizings/x.yaml"
_TOKEN = "0123456789abcdef0123456789abcdef"
_DISK = {
    "run_dir": "d", "plan_id": "p", "rows": [], "review_declared_paths": [],
    "test_targets": [], "marker_path": "m", "head_sha": "c" * 40,
}
_LANDED = {"committed": True, "sha": "abc1234", "error": None, "refused": None}
_MET = {"items": [{"id": "R1", "status": "met", "wired": True}, {"id": "R2", "status": "met", "wired": True}]}
_UNMET = {"items": [
    {"id": "R1", "status": "not_met", "essential": True, "remaining": ["muse.py still unchanged"]},
    {"id": "R2", "status": "not_met", "essential": True, "remaining": ["stale allowlist test"]},
]}
_NODE_PROGRAM = WORKFLOW_FAKE_JS + r"""
const src = require('fs').readFileSync(process.env.SRC_FILE, 'utf8').replace(/^export const meta/m, 'const meta');
const cfg = JSON.parse(process.env.CFG);
const workflow = makeWorkflow(cfg);
const calls = [];
const agent = async (prompt, opts) => {
  const label = opts && opts.label;
  calls.push({ label, prompt: String(prompt), agentType: opts && opts.agentType });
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


def _resume(rows: list[str], owner_route: list[dict] | None = None, action: str = LEG_FIXER) -> dict:
    return {
        "run_id": "ask-prior", "plan": _PLAN, "blocking": rows, "halt_sha": "a" * 40,
        "remaining": {
            "R1": {"remaining": ["muse.py still unchanged"], "evidence": "e"},
            "R2": {"remaining": ["stale allowlist test"], "evidence": "e"},
            "R3": {"remaining": ["foreign write"], "evidence": "e"},
        },
        RESUME_LEDGER_LEG_FIELD: {
            "action": action, "writes": ["pkg/muse.py"], "unwritable": [], "em_owed": [], "reason": "",
            "owner_route": owner_route or [],
        },
    }


def _script(monkeypatch, resume: dict) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(
        ask_compose, "compose_time_gate_reply",
        lambda *_a, **_k: {
            "arm": "m_plus", "halt": None, "baton": None, "resume_ledger": resume, "tshirt": "M",
            "route": "spec-dispatch", "run_id": "run-1", "sizing_path": _SIZING, "stage_reply": stage_reply(_DISK),
        },
    )
    return compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=_SIZING, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs", in_run_commit=True, **REVIEW_KW,
    )


def _run(script: str, *, verify: dict, resume: dict) -> dict:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not on PATH")
    gate_reply = {
        "arm": "m_plus", "halt": None, "baton": None, "resume_ledger": resume,
        "tshirt": "M", "route": "spec-dispatch", "stage_reply": stage_reply(_DISK),
    }
    cfg = {
        "token": _TOKEN, "verify": {**verify, "late_rows": []}, "commit": _LANDED, **readers_cfg(),
        "replies": {"gate": gate_reply, "gate-stage": gate_reply, "late-rows-read": {"late_rows": []}},
    }
    proc = subprocess.run(
        [node, "-"], input=_NODE_PROGRAM, capture_output=True, text=True, encoding="utf-8", timeout=60,
        env={**os.environ, "SRC_FILE": payload_file(script), "CFG": json.dumps(cfg)}, **no_console_creationflags(),
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _go(monkeypatch: pytest.MonkeyPatch, *, verify: dict, resume: dict) -> dict:
    return _run(_script(monkeypatch, resume), verify=verify, resume=resume)


def _labeled(out: dict, label: str) -> list[dict]:
    return [c for c in out["calls"] if c["label"] == label]


def test_a_fixer_action_runs_one_executor_leg_per_row_carrying_its_remaining_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _go(monkeypatch, verify=_MET, resume=_resume(["R1", "R2"]))
    fixers = _labeled(out, "ledger-fixer")
    assert len(fixers) == 2, [c["label"] for c in out["calls"]]
    assert "muse.py still unchanged" in fixers[0]["prompt"] and "stale allowlist test" not in fixers[0]["prompt"]
    assert "stale allowlist test" in fixers[1]["prompt"]
    assert not _labeled(out, "ledger-remaining")
    assert len(_labeled(out, "verify")) == 1
    labels = [c["label"] for c in out["calls"]]
    assert labels.index("ledger-fixer") < labels.index("verify")
    assert out["result"]["halted_by"] is None, out["result"]["halted_by"]


def test_a_dispatch_action_still_runs_the_single_remaining_leg_and_no_fixer(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _go(monkeypatch, verify=_MET, resume=_resume(["R1", "R2"], action="dispatch"))
    assert _labeled(out, "ledger-remaining") and not _labeled(out, "ledger-fixer")


def test_a_row_the_owner_route_names_gets_no_fixer_leg(monkeypatch: pytest.MonkeyPatch) -> None:
    route = [{"id": "R3", "owner": "other-repo"}]
    out = _go(monkeypatch, verify=_MET, resume=_resume(["R1", "R3"], owner_route=route))
    fixers = _labeled(out, "ledger-fixer")
    assert len(fixers) == 1 and "muse.py still unchanged" in fixers[0]["prompt"]
    assert "foreign write" not in fixers[0]["prompt"]


def test_fixer_legs_are_uncapped_one_per_row_however_many_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    ids = [f"R{n}" for n in range(1, 9)]
    resume = _resume(ids)
    resume["remaining"] = {i: {"remaining": [f"{i} line"], "evidence": "e"} for i in ids}
    out = _go(monkeypatch, verify=_MET, resume=resume)
    assert len(_labeled(out, "ledger-fixer")) == len(ids)


def test_a_still_unmet_row_after_the_fixer_halts_same_reason_rehalt_naming_the_owner_route(monkeypatch: pytest.MonkeyPatch) -> None:
    route = [{"id": "R3", "owner": "other-repo"}]
    out = _go(monkeypatch, verify=_UNMET, resume=_resume(["R1", "R2", "R3"], owner_route=route))
    halted = out["result"]["halted_by"]
    assert len(_labeled(out, "verify")) == 1
    assert halted["halted"] == SAME_REASON_REHALT and halted["kind"] == SAME_REASON_REHALT
    assert halted["owner_route"] == route
    na = halted["next_action"]
    assert na["kind"] == "owner_route" and na["op"] is None
    assert na["params"]["rows"] == ["R1", "R2"] and na["params"]["owner_route"] == route
    assert "R3 -> other-repo" in na["params"]["note"] and "do not resume it unchanged" in na["params"]["note"]


def test_a_ledger_check_halt_without_a_fixer_leg_keeps_its_kind_and_refire_advice(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _go(monkeypatch, verify=_UNMET, resume=_resume(["R1", "R2"], action="dispatch"))
    halted = out["result"]["halted_by"]
    assert halted["halted"] == "ledger-check"
    assert halted["next_action"]["kind"] == "refire"
