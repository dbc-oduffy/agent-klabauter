"""The composed M+ block run under node: review waves per ask are capped by size, counted across refires."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, halted_run, requirements_ledger
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW, compose_ask_script

pytestmark = [
    pytest.mark.usefixtures("m_plus_known_arm"),
    pytest.mark.spawns_process,
    pytest.mark.cadence,
    pytest.mark.skipif(shutil.which("node") is None, reason="node not on PATH"),
]

SIZING = "state/sizings/2026-12/2026-12-22-aaaaaa-caps.yaml"
PLAN = "docs/plans/2026-12/2026-12-22-caps.md"


@pytest.fixture(autouse=True)
def _readable_script(monkeypatch):
    """No runner cap, hoist or minify: the harness carves the M+ block by its source text."""
    monkeypatch.setattr(ask_compose._emit, "runner_byte_cap", lambda: None)
    monkeypatch.setattr(ask_compose._prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(ask_compose, "_OVERFLOW_TEXT_BYTES", 10**9)


def _repo(tmp_path: Path, size: str) -> Path:
    (tmp_path / SIZING).parent.mkdir(parents=True)
    (tmp_path / SIZING).write_text(f"tshirt: {size}\nplan: {PLAN}\n", encoding="utf-8")
    return tmp_path


def _compose(repo: Path, run_id: str) -> str:
    return compose_ask_script(
        repo_root=str(repo), prompt=None,sizing_rel=SIZING, run_id=run_id, session_id=None,
        wrap_stage=lambda t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", **REVIEW_KW,
    )


def _m_block(script: str) -> str:
    start = script.index("phase('plan');", script.index("_gate.arm === 'm_plus') {"))
    return script[start : script.index("\n  }\n", start)]


def _run(script: str, *, size: str, verdicts: list) -> dict:
    """Run the M+ block with a stubbed planBlitz (one pull per queued verdict, ready once spent) and agent."""
    block = _m_block(script)
    decls = "\n".join(
        m.group(0) for m in re.finditer(r"^const (?:_[A-Za-z0-9_]+) = .*;$", script, re.M)
        if not m.group(0).startswith(("const _blitzCall", "const _SESSION_ID"))
    )
    blitz_decl = "\n".join(re.findall(r"^const _blitzCall = .*;$", script, re.M))
    names = sorted(set(re.findall(r"(?<![\w.'])(_[A-Za-z]\w*)", decls + block + blitz_decl)))
    declared = set(re.findall(r"(?:const|let|var|function)\s+(_[A-Za-z]\w*)", decls + block + blitz_decl))
    stubs = "".join(
        f"try {{ eval({json.dumps(n)}) }} catch {{ globalThis.{n} = anyStub() }}\n"
        for n in names if n not in declared
    )
    js = f"""
const anyStub = () => {{ const f = function () {{ return ''; }}; return f; }};
const REPO_ROOT = 'REPO';
const calls = {{ blitz: [], labels: [] }};
const verdicts = {json.dumps(verdicts)};
globalThis.phase = () => {{}};
globalThis.log = () => {{}};
globalThis.planBlitz = async (args) => {{
  const b = args.batons[0];
  calls.blitz.push({{ plan: b.planPath, trail: args.trailDir }});
  const v = verdicts.shift();
  if (!v) return {{ ready: [{{ planPath: {json.dumps(PLAN)} }}] }};
  return {{ ready: [], pulled: [{{ planPath: {json.dumps(PLAN)}, blocking: ['f' + calls.blitz.length],
    reviews: [{{ reviewer: 'staff-eng', verdict: v }}] }}] }};
}};
globalThis.agent = async (_p, o) => {{
  calls.labels.push(o.label);
  const verdict = o.label === 'plan-apply-last-round' ? 'ready' : 'blocked';
  return {{ plan_rel: {json.dumps(PLAN)}, verdict, pull_class: 'none', stage_reply: {{}} }};
}};
let _halted = null, _planRel = null, _runId = 'r', _sizingRel = {json.dumps(SIZING)};
let _gate = {{ arm: 'm_plus', tshirt: {json.dumps(size)} }};
let _stagedManifest = null, _splitSlices = null, _splitFan = null, _spineFallback0 = null;
{decls}
{stubs}
globalThis._planSeen = (p) => p; globalThis._planNow = (p) => p;
globalThis._reusePhase = () => false; globalThis._phaseVerdict = () => null;
globalThis._adoptStageReply = async () => {{}}; globalThis._haltOnUsageLimit = () => {{}};
globalThis._blitzStageRead = async () => {{}};
{blitz_decl}
(async () => {{
  {block}
  console.log(JSON.stringify({{ ...calls, planRel: _planRel, halted: _halted }}));
}})();
"""
    out = subprocess.run(
        ["node", "-"], input=js, capture_output=True, text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert out.returncode == 0, out.stderr[-3000:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def _record_round(repo: Path, run_id: str, trail: str, verdict: str, *, applied: bool = False) -> None:
    wave = repo / "scratch" / "warp" / run_id / trail / "wave-0"
    wave.mkdir(parents=True)
    record = repo / halted_run.RECORD_DIR_ROOT / run_id
    record.mkdir(parents=True, exist_ok=True)
    requirements_ledger._write_run(record, {"sizing_rel": SIZING})
    (wave / "caps.review-coordinator-staff-eng-pointer.md").write_text(
        json.dumps({"sidecarPath": "s.md", "verdict": verdict}), encoding="utf-8"
    )
    if applied:
        (wave / "caps.findings-applied.json").write_text("{}", encoding="utf-8")
    (repo / PLAN).parent.mkdir(parents=True, exist_ok=True)
    (repo / PLAN).write_text("plan\n", encoding="utf-8")


def _fire_and_refire(tmp_path: Path, size: str) -> tuple[int, list]:
    """A first fire and two refires, every review unsaveable-free and the plan pulled each wave."""
    repo = _repo(tmp_path, size)
    waves, plans = 0, []
    for fire in range(3):
        run_id = f"warp-2026-12-22-aaaaaa-caps-2026122{2 + fire}T000000-abc{fire}"
        got = _run(_compose(repo, run_id), size=size, verdicts=["PIVOT", "PIVOT", "PIVOT"])
        for call in got["blitz"]:
            _record_round(repo, run_id, call["trail"].rsplit("/", 1)[-1], "WARN")
        waves += len(got["blitz"])
        plans.append(got["planRel"])
    return waves, plans


@pytest.mark.parametrize("size,cap", [("L", 1), ("XL", 2), ("XXL", 2)])
def test_review_waves_are_capped_across_refires(tmp_path, size, cap):
    repo_waves, plans = _fire_and_refire(tmp_path, size)
    assert repo_waves <= cap
    if size == "L":
        assert repo_waves == 1
    assert plans == [PLAN] * 3


def test_unsaveable_first_wave_revises_and_rereviews_up_to_the_cap(tmp_path):
    got = _run(_compose(_repo(tmp_path, "XL"), "run-1"), size="XL", verdicts=["PIVOT", "PIVOT"])
    assert len(got["blitz"]) == 2
    assert got["labels"].count("plan-revise") == 1
    assert got["labels"].count("plan-apply-last-round") == 1
    assert got["blitz"][1]["trail"].endswith("/blitz-r2")
    assert got["planRel"] == PLAN


def test_l_pivot_is_applied_without_a_second_review(tmp_path):
    got = _run(_compose(_repo(tmp_path, "L"), "run-1"), size="L", verdicts=["PIVOT"])
    assert len(got["blitz"]) == 1
    assert got["labels"] == ["plan-apply-last-round"]


def test_m_keeps_its_in_run_wave_count(tmp_path):
    got = _run(_compose(_repo(tmp_path, "M"), "run-1"), size="M", verdicts=["PIVOT", "PIVOT"])
    assert len(got["blitz"]) == 2
    assert "plan-apply-last-round" not in got["labels"]


@pytest.mark.parametrize("verdict", ["PIVOT", "ABORT"])
@pytest.mark.parametrize("size,below_cap", [("L", False), ("XL", True)])
def test_a_refire_with_a_replan_reason(tmp_path, size, below_cap, verdict):
    repo = _repo(tmp_path, size)
    _record_round(repo, "warp-2026-12-22-aaaaaa-caps-20261222T000000-abc0", "blitz", verdict)
    got = _run(_compose(repo, "run-2"), size=size, verdicts=[])
    assert len(got["blitz"]) == (1 if below_cap else 0)
    if below_cap:
        assert got["blitz"][0]["trail"].endswith("/blitz-r2")
    else:
        assert got["labels"] == ["plan-apply-last-round"]


def test_a_spent_reason_keeps_the_plan(tmp_path):
    repo = _repo(tmp_path, "XL")
    _record_round(repo, "warp-2026-12-22-aaaaaa-caps-20261222T000000-abc0", "blitz", "PIVOT", applied=True)
    got = _run(_compose(repo, "run-2"), size="XL", verdicts=[])
    assert got["blitz"] == []
    assert got["planRel"] == PLAN
