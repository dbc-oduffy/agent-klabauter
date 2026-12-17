"""compose_ask_script on an XL/XXL sizing: the xl_ceremony shadow rides inside planBlitz over the em-brief shadow; below XL the script is unchanged."""

from __future__ import annotations

import re
import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, emit, xl_ceremony
from coordinator_core.ops.dispatch_emit.ask_brief import EmBrief
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

pytestmark = pytest.mark.usefixtures("m_plus_known_arm")

_SIZING_REL = "state/sizings/xl-probe.yaml"
_BLITZ_TEXT = "export const meta = { phases: [{ title: 'Size' }] }\nconst batons = []\nreturn { ready: [] }\n"
_BRIEF = EmBrief(text="Frame: the plan", source="inline", context=())
_PLAN_BLITZ_OPEN = re.compile(r"const planBlitz\s*=\s*\(\(\)\s*=>\s*\{")
_PLAN_BLITZ_CLOSE = re.compile(r"return planBlitz;\s*\}\)\(\);")
_OVERRIDE_LITERAL = '{"coordinator:plan-author":"sonnet","coordinator:overengineering-reviewer":"sonnet"}'


@pytest.fixture(autouse=True)
def _runner_cap_lifted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)


def _compose(tmp_path, tshirt: str, **over) -> str:
    sizing = tmp_path / _SIZING_REL
    sizing.parent.mkdir(parents=True, exist_ok=True)
    sizing.write_text(
        yaml.safe_dump({"estimate": {"tshirt": tshirt}, "route": "plan", "status": "routed", "intent": "xl probe"}),
        encoding="utf-8",
    )
    kw = dict(
        repo_root=str(tmp_path),
        prompt=None,
        sizing_rel=_SIZING_REL,
        run_id="run-1",
        session_id=None,
        plan_blitz_text=_BLITZ_TEXT,
        **REVIEW_KW,
    )
    kw.update(over)
    return ask_compose.compose_ask_script(**kw)


def _plan_blitz_span(script: str) -> tuple[int, int]:
    """(start, end) of the planBlitz definition in the script, formatted or minified."""
    return _PLAN_BLITZ_OPEN.search(script).start(), _PLAN_BLITZ_CLOSE.search(script).end()


def _squeezed(text: str) -> str:
    return re.sub(r"\s+", "", text)


@pytest.mark.parametrize("tshirt", ["XL", "XXL"])
def test_xl_sizing_carries_the_shadow_inside_plan_blitz(tmp_path, tshirt):
    script = _compose(tmp_path, tshirt)
    start, end = _plan_blitz_span(script)
    body = _squeezed(script[start:end])
    assert _OVERRIDE_LITERAL in body
    assert '["XL","XXL"].includes(' in body
    assert '"coordinator:staff-eng"' in body


def test_xl_legs_array_is_declared_at_script_level_before_plan_blitz(tmp_path):
    script = _compose(tmp_path, "XL")
    start, _ = _plan_blitz_span(script)
    name = re.search(r"(\w+)\.push\(\{\s*agentType:\s*k", script).group(1)
    decl = re.search(rf"const {name}\s*=\s*\[\];", script)
    assert decl and decl.start() < start


def test_the_shadow_composes_over_the_em_brief_shadow(tmp_path):
    script = _compose(tmp_path, "XL", em_brief=_BRIEF)
    start, end = _plan_blitz_span(script)
    body = _squeezed(script[start:end])
    inner = re.search(r"const(\w+)=\(p,o\)=>(\w+)\((\w+)\+p\+\(/\^\(\?:premise\|prior-art\):/", body)
    assert inner, "the inner agent must prefix the em brief"
    wrap = re.search(r"constagent=\(\(a\)=>\(p,o\)=>\{", body)
    assert wrap and wrap.start() > inner.start()
    assert body.count(f"}})({inner.group(1)});") == 1


def test_the_shadow_stands_alone_without_an_em_brief(tmp_path):
    script = _compose(tmp_path, "XL")
    start, end = _plan_blitz_span(script)
    body = _squeezed(script[start:end])
    assert re.search(r"const\w+=\(p,o\)=>\w+\(p\+\(/\^\(\?:premise\|prior-art\):/", body)
    assert _OVERRIDE_LITERAL in body


@pytest.mark.parametrize("tshirt", ["M", "L"])
def test_below_xl_the_script_has_no_shadow(tmp_path, tshirt):
    script = _compose(tmp_path, tshirt, em_brief=_BRIEF)
    squeezed = _squeezed(script)
    assert _OVERRIDE_LITERAL not in squeezed
    assert ".push({agentType:k" not in squeezed
    assert "premise|prior-art" not in squeezed


@pytest.mark.parametrize("label", xl_ceremony.OPUS_REPLAN_LABELS)
def test_ask_level_replan_legs_sit_outside_plan_blitz_and_plan_author_keeps_its_opus_pin(tmp_path, label):
    script = _compose(tmp_path, "XL")
    _, end = _plan_blitz_span(script)
    assert label in script[end:]
    assert emit._AGENT_MODELS["coordinator:plan-author"] == "opus"
    assert xl_ceremony.XL_TIER_OVERRIDES["coordinator:plan-author"] != emit._AGENT_MODELS["coordinator:plan-author"]


def test_wrap_stage_without_a_wrap_is_the_incumbent_shape():
    fn, _ = ask_plan_blitz.wrap_stage(_BLITZ_TEXT)
    assert "const agent" not in fn
    fn, _ = ask_plan_blitz.wrap_stage(_BLITZ_TEXT, agent_prefix_var="_B")
    assert "const agent = (p, o) => _askAgent(_B + p, o);\n" in fn
    assert ask_plan_blitz.WRAP_INNER_VAR not in fn


def test_wrap_stage_refuses_a_top_level_agent_under_a_wrap_alone():
    with pytest.raises(ask_plan_blitz.AskPlanBlitzRefused):
        ask_plan_blitz.wrap_stage(_BLITZ_TEXT + "const agent = 1\n", agent_wrap_js="x")

