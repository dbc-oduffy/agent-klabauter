"""A default-arguments emitted engine-ask script inherits the EM's model family and adds no approval mechanism."""

from __future__ import annotations

import re
from unittest import mock

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, em_family
from coordinator_core.ops.dispatch_emit.ask_compose import compose_ask_script
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW

pytestmark = pytest.mark.complete

_BASE = "a" * 40
_APPROVAL_OPTS = re.compile(
    r"permissionMode|permission_mode|allowedTools|allowed_tools|disallowedTools|canUseTool|"
    r"bypassPermissions|dangerously|acceptEdits|requireApproval|approvalGate|askUser|--yolo",
    re.IGNORECASE,
)
_MODEL_OPT = re.compile(r"\bmodel:\s*'([^']*)'")


_ROADMAP = (
    "export const meta = { name: 'rb', description: 'd', phases: [{ title: 'RB' }] };\n"
    "await agent(p, {model:'zai-glm-5-3', label:'a', phase:'RB'});\nawait agent(p, {model:'haiku', label:'b', phase:'RB'});\nreturn {};\n"
)


def _compose() -> str:
    kw = dict(
        repo_root="REPO",
        prompt="add a thing",
        sizing_rel=None,
        run_id="run-1",
        session_id=None,
        wrap_stage=lambda text: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
        plan_blitz_text="stub",
        run_base_sha=_BASE,
        roadmap_blitz_text=_ROADMAP,
        **REVIEW_KW,
    )
    with mock.patch.object(ask_compose._emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9):
        return compose_ask_script(**kw)


@pytest.fixture
def claude_em(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose._emit._em_family, "em_family", lambda _root: "claude")


def test_every_agent_call_carries_a_model_in_the_em_family(claude_em) -> None:
    script = _compose()
    models = _MODEL_OPT.findall(script)
    assert models
    assert set(models) <= set(em_family.CLAUDE_EMITTABLE)


def test_no_foreign_family_pin_survives_in_the_emitted_script(claude_em) -> None:
    assert "zai-glm-5-3" not in _compose()


def test_an_in_family_embedded_pin_is_kept_and_a_foreign_one_replaced(claude_em) -> None:
    out = ask_compose._hold_embedded_models_to_em_family("a({model:'opus'}); b({model: 'zai-glm-5-3'}); c({model:x})")
    assert "model:'opus'" in out and "zai-glm-5-3" not in out and "model:x" in out


def test_with_no_em_family_the_embedded_pin_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask_compose._emit._em_family, "em_family", lambda _root: None)
    assert ask_compose._hold_embedded_models_to_em_family("b({model:'zai-glm-5-3'})") == "b({model:'zai-glm-5-3'})"


def test_a_belt_provider_agent_call_is_held_to_the_em_family(claude_em) -> None:
    from coordinator_core.ops.dispatch_emit import research_belt_legs

    js = research_belt_legs._provider_js({"plugin": "p", "agent_type": "some-ue:researcher", "model": "zai-glm-5-3"})
    assert _MODEL_OPT.findall(js) and set(_MODEL_OPT.findall(js)) <= set(em_family.CLAUDE_EMITTABLE)
    assert "zai-glm-5-3" not in js


def test_the_emitted_script_adds_no_approval_mechanism(claude_em) -> None:
    script = _compose()
    assert _APPROVAL_OPTS.findall(script) == []
