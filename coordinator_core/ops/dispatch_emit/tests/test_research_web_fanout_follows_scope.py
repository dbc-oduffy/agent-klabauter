"""A corpus web research run fans specialists and relay over the scope stage's returned topics, not the emit-time question count."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import research_emit
from coordinator_core.ops.dispatch_emit.fanout_cost import RUNTIME_GROUP_MAX_ITEMS
from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_pipeline_script
from coordinator_core.ops.dispatch_emit.pipeline_contract import FanOut, Manifest, PipelineInputs, Stage
from coordinator_core.ops.dispatch_emit.pipeline_manifest import load_manifest, validate
from coordinator_core.ops.dispatch_emit.tests.pipeline_graph import agent_graph
from coordinator_core.ops.dispatch_emit.tests.test_cli_research_route import _real_content_root

_SCOPE_SCHEMA = {
    "type": "object",
    "properties": {"topics": {"type": "array", "items": {"type": "string", "pattern": "^[a-z]$"}}},
    "required": ["topics"],
}
_SPECIALIST_SCHEMA = {
    "type": "object",
    "properties": {"letter": {"type": "string"}, "challenged": {"type": "array"}},
}


def _phase_block(script: str, phase: str) -> str:
    return script.split(f"phase('{phase}');")[1].split("phase(")[0]


def _stage(id, fan_out, depends_on=(), schema=None, produces_brief=False):
    return Stage(
        id=id, agent_type="coordinator:research-specialist", model="sonnet", template=f"{id}.md",
        schema=schema, web_caller=False, depends_on=tuple(depends_on), fan_out=fan_out,
        output="{{scratch_dir}}/{{item}}-" + id + ".md" if fan_out.kind == "over" else "{{scratch_dir}}/" + id + ".md",
        produces_brief=produces_brief,
    )


def _fixture_manifest() -> Manifest:
    stages = (
        _stage("scope", FanOut("none"), schema="scope.json", produces_brief=True),
        _stage("specialists", FanOut("over", "scope", "topics"), ["scope"], schema="specialist.json"),
        _stage("relay", FanOut("over", "scope", "topics"), ["specialists"]),
    )
    return Manifest(
        pipeline="web-fixture", root=Path("m"), flags={}, stages=stages,
        templates={
            "scope.md": "Scope {{brief}}",
            "specialists.md": "Research {{item}} in {{scratch_dir}}",
            "relay.md": "Relay {{item}} in {{scratch_dir}}",
        },
        schemas={"scope.json": _SCOPE_SCHEMA, "specialist.json": _SPECIALIST_SCHEMA},
        sha256="0" * 64,
    )


def _compose(manifest: Manifest, topics=("a", "b", "c", "d")) -> str:
    lists = {"topics": topics} if "topics" in manifest.lists else {}
    inputs = PipelineInputs(brief="brief.md", subjects=(), scratch_dir="scratch/x", flags={}, lists=lists)
    return compose_pipeline_script(
        manifest, inputs, validate(manifest, inputs), run_id="pipeline-web-r1", agent_type_host=None
    )


def test_web_topics_are_not_seeded_from_the_question_count():
    default = research_emit.CORPUS_DEFAULT_LISTS["web"]
    assert research_emit.corpus_default_lists("web", ["q"]) == default
    assert research_emit.corpus_default_lists("web", ["q"] * 5) == default
    assert research_emit.corpus_default_lists("web", ["q"]) != {"topics": ("a",)}


def test_notebooklm_notebooks_still_seed_one_per_question():
    assert research_emit.corpus_default_lists("notebooklm", ["q"] * 3) == {"notebooks": ("A", "B", "C")}


def test_the_fixture_manifest_fans_over_the_scope_return_at_run_time():
    script = _compose(_fixture_manifest())
    graph = agent_graph(script)
    assert [(g["has_schema"], g["fanned"]) for g in graph] == [(True, False), (True, True), (False, True)]
    for phase in ("specialists", "relay"):
        block = _phase_block(script, phase)
        assert "['scope']['topics']" in block
        assert "items.length === 0" in block
        assert '"a"' not in block and "'a'" not in block


def test_relay_groups_at_run_time_while_specialists_keep_one_agent_per_topic():
    script = _compose(_fixture_manifest())
    specialists, relay = _phase_block(script, "specialists"), _phase_block(script, "relay")
    assert "groupPromptOf(" not in specialists
    assert "groupPromptOf(" in relay
    assert f"c += {RUNTIME_GROUP_MAX_ITEMS}" in relay


def _real_web_manifest() -> Manifest:
    manifest = load_manifest(_real_content_root(), "web")
    fans = {s.id: s.fan_out for s in manifest.stages if s.id in ("specialists", "relay")}
    if any(f.inputs == "topics" for f in fans.values()):
        pytest.skip("DoE web manifest still fans over inputs.topics (scope-return fan-out not installed)")
    return manifest


def test_the_real_web_manifest_fans_specialists_and_relay_over_the_scope_return():
    manifest = _real_web_manifest()
    by_id = {s.id: s for s in manifest.stages}
    for stage_id in ("specialists", "relay"):
        assert by_id[stage_id].fan_out == FanOut(kind="over", source="scope", field="topics")
    schema = manifest.schemas[by_id["scope"].schema]
    assert schema["properties"]["topics"]["type"] == "array"
    assert schema["properties"]["topics"]["items"]["pattern"] == "^[a-z]$"


def test_the_real_web_manifest_composes_with_a_schema_on_the_brief_producing_scope_stage():
    manifest = _real_web_manifest()
    script = _compose(manifest)
    assert next(s for s in manifest.stages if s.id == "scope").produces_brief
    assert "['scope']['topics']" in _phase_block(script, "Specialists")
