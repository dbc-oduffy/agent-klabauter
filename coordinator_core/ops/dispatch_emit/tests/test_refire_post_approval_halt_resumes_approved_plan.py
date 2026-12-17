"""A refire after a halt past plan approval resumes the approved plan: no re-author, no re-review."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_gate, halted_run, kept_work, phase_ledger
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import ACCEPTED, REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan

RUN = "ask-20261001T000000-aaaaaa"
NEW_RUN = "ask-20261002T000000-bbbbbb"

POST_APPROVAL_KINDS = [
    pytest.param("stage_agent_refused", id="stage"),
    pytest.param("footprint_gap", id="execute"),
    pytest.param("test_indeterminate", id="verify-test"),
    pytest.param("verify_reply_missing", id="verify-criterion"),
    pytest.param("ledger-check", id="ledger-check"),
    pytest.param("all-landed", id="all-landed"),
    pytest.param("commit", id="commit"),
]


@pytest.fixture(autouse=True)
def _no_bind(monkeypatch):
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)
    monkeypatch.setattr(ask_gate, "_plan_gate_resume_ready", lambda *a: False)


def _halt_after_approval(repo, kind):
    """An M+ plan-route sizing whose plan is stamped `executing` with one coded row, halted at `kind`."""
    (repo / ".git").mkdir(exist_ok=True)
    _put(repo, tshirt="M", route="plan", accepted=ACCEPTED, plan=PLAN_REL)
    _plan(repo, rows=[("C1", "coded"), ("C2", "open")])
    plan_path = repo / PLAN_REL
    plan_path.write_text(
        plan_path.read_text(encoding="utf-8").replace("run_id: fixture\n", "run_id: fixture\nstatus: executing\n", 1),
        encoding="utf-8",
        newline="\n",
    )
    gate_record = {"plan": PLAN_REL, "plan_sha256": "0" * 64, "reviews": [], "coverage": None}
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted=kind, sizing_rel=REL, plan_rel=PLAN_REL)
    target = repo / "some" / "C1.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"print('c1')\n")
    kept_work.write(record, kept_work.kept_chunks(repo, {"some/C1.py": "C1"}, {"some/C1.py": "halt-record-only"}), gate_record)


def _reply(repo):
    return ask_gate._handler({"sizing_path": REL, "run_id": NEW_RUN}, repo_root=repo / ".git")


@pytest.mark.parametrize("kind", POST_APPROVAL_KINDS)
def test_refire_after_a_post_approval_halt_resumes_the_approved_plan(repo, kind):  # noqa: F811
    _halt_after_approval(repo, kind)
    reply = _reply(repo)
    phases = reply["resume_phases"]
    assert reply["resume_plan"] == PLAN_REL
    assert {"plan", "plan_review"} <= set(phases["reuse"])
    assert not {"plan", "plan_review"} & set(phases["rerun"])
    assert phase_ledger.HALT_PHASE[kind] in phases["rerun"]


def test_premise_widened_halt_still_replans(repo):  # noqa: F811
    _halt_after_approval(repo, "premise_widened")
    phases = _reply(repo)["resume_phases"]
    assert "plan" in phases["rerun"]
    assert "plan" not in phases["reuse"] and "plan_review" not in phases["reuse"]


def test_composed_resume_script_adopts_the_gate_plan_without_a_plan_blitz(monkeypatch):
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: ask_compose.ARM_M_PLUS)
    script = compose_ask_script(
        repo_root="REPO", prompt=None, sizing_rel=REL, run_id="run-1", session_id=None,
        wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub", script_path="x.mjs", resume_script=True, **REVIEW_KW,
    )
    guard = "(_reusePhase('plan') && _reusePhase('plan_review'))) && _gate.resume_plan"
    adopt = script.index("{ _planRel = _gate.resume_plan; }", script.index(guard))
    skip_unless_unplanned = script.index("if (!_planRel && !_halted) {", adopt)
    assert adopt < skip_unless_unplanned < script.index("const _blitz = await ", skip_unless_unplanned)
