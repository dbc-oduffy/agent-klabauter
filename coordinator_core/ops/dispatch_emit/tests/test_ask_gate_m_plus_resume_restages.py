"""The gate leg stages an M+ resume's plan (rows still to run) itself; a fresh M+ ask stages nothing."""

from __future__ import annotations

import subprocess

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, ask_stage
from coordinator_core.testing import git_setup
from coordinator_core.ops.dispatch_emit.ask_gate import gate
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan
from coordinator_core.win_portability import no_console_creationflags

pytestmark = [pytest.mark.cadence, pytest.mark.spawns_process]

_ACT = {"stage_act": True, "run_id": "r1", "cross_repo_approved": False, "gated": []}


def _git_init(repo) -> None:
    for argv in (["init", "-q"], ["config", "user.email", "t@t.example"], ["config", "user.name", "t"]):
        git_setup.run(["git", *argv], cwd=str(repo), check=True, capture_output=True, **no_console_creationflags())


def _close(repo, monkeypatch: pytest.MonkeyPatch, params: dict, verdict: dict) -> tuple[dict, list]:
    calls: list = []
    monkeypatch.setattr(ask_stage, "_handler", lambda p, r=None: calls.append(p) or {"manifest_handle": {"path": "m"}})
    (repo / ".git").mkdir(exist_ok=True)
    return ask_gate._close_gate_leg({"sizing_path": REL, **params}, verdict, repo / ".git"), calls


def test_a_halted_m_plus_run_with_rows_left_gets_its_plan_staged_by_the_gate(repo, monkeypatch):  # noqa: F811
    _git_init(repo)
    _put(repo, tshirt="M", route="plan", plan=PLAN_REL)
    _plan(repo, rows=[("A1", "coded"), ("A2", "open")])
    verdict = gate(repo, REL)
    assert verdict.halt is None and verdict.arm == "m_plus"
    assert verdict.resume_plan == PLAN_REL and verdict.resume_rows == ["A2"]

    out, calls = _close(repo, monkeypatch, _ACT, verdict.to_json())
    assert out["stage_reply"]["manifest_handle"] == {"path": "m"}
    assert len(calls) == 1
    assert calls[0]["plan_path"] == PLAN_REL and calls[0]["only_rows"] == ["A2"]
    assert calls[0]["commit_sizing_path"] == REL and "writes" not in calls[0] and "sizing_path" not in calls[0]


def test_a_fresh_m_plus_ask_stages_nothing_even_when_it_cites_a_plan(repo, monkeypatch):  # noqa: F811
    cited = {"arm": "m_plus", "halt": None, "resume_plan": PLAN_REL, "resume_rows": None}
    out, calls = _close(repo, monkeypatch, _ACT, cited)
    assert calls == [] and "stage_reply" not in out

    bare = {"arm": "m_plus", "halt": None, "resume_plan": None, "resume_rows": None}
    out, calls = _close(repo, monkeypatch, _ACT, bare)
    assert calls == [] and "stage_reply" not in out


def test_an_m_plus_resume_without_a_plan_or_with_a_halt_stages_nothing(repo, monkeypatch):  # noqa: F811
    resume = {"arm": "m_plus", "halt": None, "resume_plan": PLAN_REL, "resume_rows": ["A2"]}
    assert _close(repo, monkeypatch, _ACT, {**resume, "resume_plan": None})[1] == []
    assert _close(repo, monkeypatch, _ACT, {**resume, "halt": {"kind": "refusal"}})[1] == []


def test_a_resume_with_no_stage_act_stages_nothing(repo, monkeypatch):  # noqa: F811
    resume = {"arm": "m_plus", "halt": None, "resume_plan": PLAN_REL, "resume_rows": ["A2"]}
    assert _close(repo, monkeypatch, {"run_id": "r1"}, resume)[1] == []
