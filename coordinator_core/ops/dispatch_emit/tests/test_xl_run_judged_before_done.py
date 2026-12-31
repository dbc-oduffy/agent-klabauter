"""An XL or XXL roadmap run reports its fan-out record done only behind the criterion judge's ruling.

The roadmap arm is the XL/XXL route that plans and does not execute: its composed script skips the
verify/judge tail (`_viaRoadmap`) and closes through `dispatch.terminal_commit` given `fanout`, a call
that carries no `inline_review`. These cases drive that production entry with the parent sizing at XL
and at XXL and pin both sides: the unjudged call (production shape) reports the completion gate's
blockers; the judged case supplies `inline_review` with a judge-authored met criterion to model a
judged run, and reports none.
"""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_fanout, land_run_fanout, terminal_commit
from coordinator_core.ops.dispatch_emit import ask_fanout_contract as c
from coordinator_core.ops.dispatch_emit.ask_contract import FANOUT_RECORD_PARAM
from coordinator_core.ops.dispatch_emit.completion_gate import JUDGE_AGENT
from coordinator_core.ops.dispatch_emit.tests.test_roadmap_fanout_commit import (  # noqa: F401
    PLANS,
    RUN,
    _make_plan,
    _record,
    repo,
)

pytestmark = pytest.mark.spawns_process

PRIME_CRITERION = "every planned component lands and the seams hold"
_JUDGED = {
    "status": "met", "observation": "the planned components landed at HEAD", "sidecar": "j.md",
    "authored_by": JUDGE_AGENT, "falsifier": {"verdict": "pass", "output": "pytest -q\n3 passed", "engine_run": {"status": "pass"}},
}
_TESTS = {"status": "pass", "run": 3, "failed": 0, "sidecar": "t.md"}
BLOCKER = "verdict not judge-authored"


def _parent(root, tshirt: str) -> str:
    rel = f"state/sizings/2026-10-16-parent-{tshirt.lower()}.yaml"
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "name": "parent", "interaction_mode": "pm", "estimate": {"tshirt": tshirt, "provisional": False},
        "route": "roadmap", "xl_exit": "roadmap",
        "exit_criterion": {"statement": PRIME_CRITERION, "accepted": None},
    }
    (root / rel).write_text(yaml.safe_dump(doc), encoding="utf-8")
    return rel


def _done_step(root, tshirt: str, **extra) -> dict:
    """The roadmap run's closing call, as its composed script issues it, with the fan-out itself stubbed."""
    params = {
        "script_path": "run.mjs", "run_id": RUN,
        FANOUT_RECORD_PARAM: {"plans": [PLANS["a"]], c.PARENT_SIZING_KEY: _parent(root, tshirt)},
        **extra,
    }
    return terminal_commit._handler(params, repo_root=root / ".git")


@pytest.fixture
def stubbed_fanout(monkeypatch):
    monkeypatch.setattr(
        ask_fanout, "fanout", lambda params, root: {"exit_code": 0, "runs": [], "ready": [], "fire": []}
    )


@pytest.mark.parametrize("tshirt", ["XL", "XXL"])
def test_an_xl_or_xxl_roadmap_run_without_a_judge_ruling_reports_the_completion_gate(repo, stubbed_fanout, tshirt):
    _make_plan(repo, "a")
    _record(repo)

    out = _done_step(repo, tshirt)

    assert out["committed"] is True, out
    gate = out.get("completion_gate")
    assert gate is not None, f"{tshirt} roadmap run reported done with no completion gate over its prime criterion: {sorted(out)}"
    assert BLOCKER in gate["blockers"], gate


@pytest.mark.parametrize("tshirt", ["XL", "XXL"])
def test_the_landing_op_the_composed_script_calls_reports_the_same_gate(repo, stubbed_fanout, tshirt):
    _make_plan(repo, "a")
    _record(repo)
    params = {"run_id": RUN, FANOUT_RECORD_PARAM: {"plans": [PLANS["a"]], c.PARENT_SIZING_KEY: _parent(repo, tshirt)}}

    out = land_run_fanout.land(repo, repo / ".git", params)

    assert out["committed"] is True, out
    assert BLOCKER in out["completion_gate"]["blockers"], out


def test_a_roadmap_run_below_xl_reports_no_gate(repo, stubbed_fanout):
    _make_plan(repo, "a")
    _record(repo)

    out = _done_step(repo, "L")

    assert out["committed"] is True and "completion_gate" not in out, out


@pytest.mark.parametrize("tshirt", ["XL", "XXL"])
def test_an_xl_or_xxl_roadmap_run_with_a_judge_authored_met_criterion_reports_no_gate(repo, stubbed_fanout, tshirt):
    _make_plan(repo, "a")
    _record(repo)

    out = _done_step(repo, tshirt, inline_review={"criterion": dict(_JUDGED), "tests": dict(_TESTS)})

    assert out["committed"] is True, out
    assert "completion_gate" not in out, out["completion_gate"]
