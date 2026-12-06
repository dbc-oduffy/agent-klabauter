"""A composed research pipeline holds every agent() model to the invoking EM's family, whatever a manifest stage pins."""

from __future__ import annotations

import re
from dataclasses import replace
from types import SimpleNamespace

import pytest

from coordinator_core.ops.dispatch_emit import em_family, pipeline_compose, research_belt_legs
from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_pipeline_script
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose import _structured

_OFF_FAMILY = "zai-glm-5-3"
_MODEL_OPT = re.compile(r"\bmodel:\s*'([^']*)'")


def _family(monkeypatch: pytest.MonkeyPatch, family: str | None) -> None:
    monkeypatch.setattr(em_family, "em_family", lambda _root: family)


def _off_family_script() -> str:
    """A script composed from a manifest whose every stage pins an off-family model, as the live scouts manifest did."""
    manifest, inputs, schedule = _structured()
    stages = tuple(replace(s, model=_OFF_FAMILY) for s in manifest.stages)
    return compose_pipeline_script(
        replace(manifest, stages=stages), inputs, schedule, run_id="pipeline-structured-r1", agent_type_host=None
    )


def test_composed_script_on_a_claude_em_carries_no_off_family_pin(monkeypatch) -> None:
    _family(monkeypatch, "claude")
    script = _off_family_script()
    models = _MODEL_OPT.findall(script)
    assert models
    assert _OFF_FAMILY not in script
    assert set(models) <= set(em_family.CLAUDE_EMITTABLE)


def test_composed_script_with_no_em_family_keeps_the_declared_pin(monkeypatch) -> None:
    _family(monkeypatch, None)
    assert _OFF_FAMILY in _off_family_script()


@pytest.mark.parametrize("agent_type", ["coordinator:spike-worker", "general-purpose"])
def test_stage_model_holds_a_declared_pin_to_a_claude_em(monkeypatch, agent_type) -> None:
    _family(monkeypatch, "claude")
    assert pipeline_compose._stage_model(SimpleNamespace(model=_OFF_FAMILY), agent_type) in em_family.CLAUDE_EMITTABLE


def test_stage_model_keeps_an_in_family_pin_on_a_claude_em(monkeypatch) -> None:
    _family(monkeypatch, "claude")
    assert pipeline_compose._stage_model(SimpleNamespace(model="haiku"), "coordinator:spike-worker") == "haiku"


def test_stage_model_resolves_a_foreign_pin_to_a_non_claude_em_family(monkeypatch) -> None:
    _family(monkeypatch, "mistral")
    got = pipeline_compose._stage_model(SimpleNamespace(model="opus"), "coordinator:spike-worker")
    assert got == em_family.family_model("mistral", "coordinator:spike-worker", None)
    assert got != "opus"


@pytest.mark.parametrize("agent_type", ["acme:custom-scout", "coordinator:spike-worker"])
def test_belt_provider_model_is_held_to_a_claude_em(monkeypatch, agent_type) -> None:
    _family(monkeypatch, "claude")
    literal = research_belt_legs._provider_js({"plugin": "acme", "agent_type": agent_type, "model": _OFF_FAMILY})
    assert _OFF_FAMILY not in literal
    assert set(_MODEL_OPT.findall(literal)) <= set(em_family.CLAUDE_EMITTABLE)
