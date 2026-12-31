"""The small-ask spend cut on the composed ask script: an S plan-author on Sonnet (M and larger keep their tier), exactly one code-reviewer on XS and S whatever the test colour or diff size, and the XS worker recording its judgement."""

from __future__ import annotations

import re

import pytest

from coordinator_core.agent_pipe import model_tiers
from coordinator_core.ops.dispatch_emit import ask_compose, emit
from coordinator_core.ops.dispatch_emit.ask_compose import (
    _s_plan_author_model,
    compose_ask_script,
)
from coordinator_core.ops.dispatch_emit.em_family import bind_recorded_family
from coordinator_core.ops.dispatch_emit.small_ask_lane import S_PLAN_AUTHOR_MODEL, S_PLAN_AUTHOR_SITE_MARKER, SMALL_ARM_CODE_REVIEWERS
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.xs_review_waiver import xs_review_waived

_BLITZ_FN = "  async function planBlitz(args) {\n    return { ready: [] };\n  }"
_REVIEWER_OPT_RE = re.compile(r"agentType:\s*'coordinator:code-reviewer'")
_PLAN_LEG_RE = re.compile(r"label:\s*'(plan|plan-prep-repair)'[^}]*?model:\s*'([^']+)'")
_LEG_MODEL_RE = re.compile(r"label:\s*'(plan-revise|plan-review)'[^}]*?model:\s*'([^']+)'")


def _compose(monkeypatch: pytest.MonkeyPatch, arm: str, **over) -> str:
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: arm)
    kw = dict(
        repo_root="REPO", prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub", script_path="x.mjs",
        in_run_commit=True, **REVIEW_KW,
    )
    kw.update(over)
    return compose_ask_script(**kw)


@pytest.mark.parametrize("family", ["claude", "agy", "grok", "codex", "muse"])
def test_the_s_plan_author_and_its_prep_repair_run_on_mid_tier(monkeypatch: pytest.MonkeyPatch, family: str) -> None:
    monkeypatch.setattr(model_tiers, "agent_tiers", lambda: {"plan-author": 3})
    with bind_recorded_family(family):
        script = _compose(monkeypatch, "s")
    assert S_PLAN_AUTHOR_MODEL == "sonnet"
    expected = model_tiers.resolve(family, 2)[1]
    assert dict(_PLAN_LEG_RE.findall(script)) == {"plan": expected, "plan-prep-repair": expected}
    assert script.count(S_PLAN_AUTHOR_SITE_MARKER) == 2
    for match in _PLAN_LEG_RE.finditer(script):
        assert re.match(r",\s*effort:\s*'low'", script[match.end():])


@pytest.mark.parametrize("routed_model", ["sonnet", "haiku"])
def test_routed_plan_model_confers_no_selection(monkeypatch, routed_model):
    monkeypatch.setattr(model_tiers, "agent_tiers", lambda: {"plan-author": 3})
    resolve = ask_compose._resolve_stage_agents

    def routed(*args, **kwargs):
        types, models, routed_review = resolve(*args, **kwargs)
        return types, {**models, "plan": routed_model}, routed_review

    monkeypatch.setattr(ask_compose, "_resolve_stage_agents", routed)
    with bind_recorded_family("agy"):
        script = _compose(monkeypatch, "s")
    assert dict(_PLAN_LEG_RE.findall(script)) == {"plan": "gemini-4-carbon", "plan-prep-repair": "gemini-4-carbon"}
    assert S_PLAN_AUTHOR_SITE_MARKER not in script


def test_an_m_plus_script_keeps_its_plan_review_and_revise_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "m_plus")
    tiers = dict(_LEG_MODEL_RE.findall(script))
    assert tiers.get("plan-revise") == "opus"
    assert tiers.get("plan-review") == "opus"


def test_only_a_pinned_type_costlier_than_sonnet_takes_the_s_model() -> None:
    assert _s_plan_author_model("coordinator:plan-author", None) == "sonnet"
    assert _s_plan_author_model("coordinator:plan-author", "haiku") == "haiku"
    assert _s_plan_author_model(emit._EXECUTOR_AGENT_TYPE, None) is None
    assert _s_plan_author_model(emit._TEST_AGENT_TYPE, None) is None


def test_a_pinned_type_refuses_a_costlier_override_and_admits_a_cheaper_one_only_when_asked() -> None:
    assert emit.resolve_agent_model("coordinator:plan-author", "sonnet", cheaper_ok=True) == "sonnet"
    with pytest.raises(emit.MalformedAgentOverrideError):
        emit.resolve_agent_model("coordinator:plan-author", "sonnet")
    with pytest.raises(emit.MalformedAgentOverrideError):
        emit.resolve_agent_model(emit._TEST_AGENT_TYPE, "opus", cheaper_ok=True)
    assert emit.strictly_cheaper_model("sonnet", "opus") and not emit.strictly_cheaper_model("opus", "sonnet")
    assert not emit.strictly_cheaper_model("fable", "opus")


@pytest.mark.parametrize("arm", ["xs", "s"])
def test_a_small_arm_script_carries_exactly_one_code_reviewer_site(monkeypatch: pytest.MonkeyPatch, arm: str) -> None:
    script = _compose(monkeypatch, arm, writes=["pkg/foo.py"])
    assert SMALL_ARM_CODE_REVIEWERS == 1
    assert len(_REVIEWER_OPT_RE.findall(script.replace("agentType:'", "agentType: '"))) == 1
    if arm == "xs":
        assert not _PLAN_LEG_RE.search(script)
        assert S_PLAN_AUTHOR_SITE_MARKER not in script


def test_a_green_small_diff_still_reviews(monkeypatch: pytest.MonkeyPatch) -> None:
    ok = dict(declared_xs=True, changed_lines=12, code_paths=["pkg/foo.py"], scoped_test_targets=True, falsifier_ran=True)
    assert xs_review_waived(**ok) is False
    script = _compose(monkeypatch, "xs")
    assert "_xsWaived" not in script
    assert "const _codeReviewOwed = (_manifest?.review_code_paths ?? []).length > 0;" in script


def test_the_xs_executor_row_prompt_asks_for_its_judgement_in_the_done_line(monkeypatch: pytest.MonkeyPatch) -> None:
    script = _compose(monkeypatch, "xs")
    assert "make it and state it in your DONE line" in script
