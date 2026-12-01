"""No engine emitter composes a Workflow script that spawns an untyped or `general-purpose` agent.

Rendered half: every composer's script at default arguments carries no all-tools `agent()` call
(`narrow_agent_type.untyped_agent_calls`) and no `agentType` literal naming `general-purpose`.
Source half: a bare `"general-purpose"` string constant in emitter source is refused unless it is a
named reader, each with its reason.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from coordinator_core.hooks.support.narrow_agent_type import untyped_agent_calls
from coordinator_core.ops.dispatch_emit import (
    agent_body_dedupe,
    ask_compose,
    deferred_emit_script,
    fan_launcher,
    grind_compose as gc,
    grind_profile as gp,
    prompt_fragments,
)
from coordinator_core.ops.dispatch_emit.ask_roadmap import ROADMAP_STAGE_FN, compose_roadmap_script
from coordinator_core.ops.dispatch_emit.emit import compose_script
from coordinator_core.ops.dispatch_emit.queue_select import Manifest, ManifestEntry
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.ops.dispatch_emit.tests.test_grind_improvement_queue import _FIXTURE_DIR
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_compose_brief_and_halt import _segment, _stage
from coordinator_core.ops.dispatch_emit.tests.test_pipeline_doe_manifests import _structured
from coordinator_core.ops.dispatch_emit.pipeline_compose import compose_chain_script
from coordinator_core.ops.dispatch_emit.reverify_delivery import compose_rejudge_script, compose_reverify_script
from coordinator_core.ops.dispatch_emit.tests.test_reverify_verify_leg import _CLAIMS, _JUDGE_TYPE
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.ops.review_mint.tests.test_execute_review import _STAGE_SCHEMAS, _v5_fragment

_GENERAL_PURPOSE_TYPE = re.compile(r"""agentType\s*:\s*(['"`])\s*general-purpose\s*\1""")
_REPO = Path(__file__).resolve().parents[4]
_SHA_A, _SHA_B = "a" * 40, "b" * 40

_TYPED_BLITZ_FN = (
    "  async function planBlitz(args) {\n"
    "    await agent('size it', { label: 'size', agentType: 'coordinator:executor', model: 'sonnet' });\n"
    "    return { ready: [] };\n"
    "  }"
)
_ROADMAP_FN = (
    f"  async function {ROADMAP_STAGE_FN}() {{\n"
    "    await agent('roadmap', { label: 'rm', agentType: 'coordinator:executor', model: 'sonnet' });\n"
    "    return {};\n"
    "  }"
)

# invariant: each entry reads a manifest or fragment value and rewrites it; none may spawn.
_READER_ALLOWLIST = {
    "coordinator_core/ops/dispatch_emit/pipeline_compose.py": (
        "the manifest value a stage may still carry; _narrow_type rewrites it to a narrow type before emitting"
    ),
    "coordinator_core/roadmap/cluster_scout.py": (
        "the fragment value a scout may still carry; the dispatch decision resolves it to a narrow type"
    ),
}


def _all_tools_spawns(script: str) -> tuple[int, list[str]]:
    """Untyped-call count and the `agentType: 'general-purpose'` literals, read with schema hoists inlined."""
    text = agent_body_dedupe.resolve_schema_refs(script)
    return untyped_agent_calls(text), [m.group(0) for m in _GENERAL_PURPOSE_TYPE.finditer(text)]


def _assert_narrow(script: str) -> None:
    untyped, literals = _all_tools_spawns(script)
    assert (untyped, literals) == (0, [])


def _row(row_id: str, path: str) -> WaveRow:
    return WaveRow(
        id=row_id, title=f"t-{row_id}", surface="s", writes=[path], reads=[], depends_on=[],
        body=f"Spec: docs/plans/p.md ({row_id})\nSummary: x.\n",
    )


def _plan_script() -> str:
    return compose_script(
        [[_row("A", "a.py")]], name="wf", description="d", plan_path="docs/plans/p.md",
        predispatch=False, review_specs=[], **REVIEW_KW,
    )


def _ask_script(root: Path, *, hoist: bool, monkeypatch) -> str:
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", hoist)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    return ask_compose.compose_ask_script(
        repo_root=str(root), prompt=None, sizing_rel="state/sizings/x.yaml", run_id="run-1", session_id=None,
        wrap_stage=lambda _t: (_TYPED_BLITZ_FN, ["Size", "Plan"]), plan_blitz_text="stub",
        script_path="scratch/warp/x.mjs", **REVIEW_KW,
    )


def _roadmap_script() -> str:
    return compose_roadmap_script(
        repo_root="/repo", sizing_rel="state/sizings/x.yaml", run_id="run-1", interaction_mode=None,
        roadmap_text="stub", plan_blitz_fn=_TYPED_BLITZ_FN, plan_blitz_phases=[], plan_blitz_args=None,
        wrap_roadmap=lambda _t: (_ROADMAP_FN, []),
    )


def _reverify_fragment() -> tuple[dict, dict]:
    fragment = _v5_fragment()
    fragment["execute_review"]["stages"].append(
        {"kind": "judge", "agents": [{"agentType": _JUDGE_TYPE, "model": "sonnet", "effort": "low", "schema": "judge-result"}]}
    )
    return fragment, {**_STAGE_SCHEMAS, "judge-result": {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"]}}


def _reverify_script(rerun_tests: bool) -> str:
    fragment, schemas = _reverify_fragment()
    return compose_reverify_script(
        fragment=fragment, stage_schemas=schemas, plan_path="p.md", run_record_rel="r.md", plan_id="pln-1",
        run_base_sha=_SHA_A, head_sha=_SHA_B, claims=_CLAIMS, rerun_tests=rerun_tests,
    )


def _rejudge_script() -> str:
    fragment, schemas = _reverify_fragment()
    return compose_rejudge_script(
        fragment=fragment, stage_schemas=schemas, plan_path="p.md", plan_id="pln-1",
        run_base_sha=_SHA_A, head_sha=_SHA_B,
    )


def _launcher_script(root: Path) -> str:
    child = fan_launcher.LaunchChild(
        run_id="run-1", sizing_rel="state/sizings/x.yaml",
        emit_params={"ask": True, "sizing_path": "state/sizings/x.yaml", "reserved_run_id": "run-1"},
    )
    reply = {"path": "scratch/warp/run-1.workflow.mjs", "run_id": "run-1", "fire_args": {}}
    return fan_launcher.write_launcher(root, "parent-1", [child], None, [reply]).read_text(encoding="utf-8")


def _grind_script() -> str:
    profile = gp.load_profile("fixture", _FIXTURE_DIR)
    manifest = Manifest(
        entries=(ManifestEntry(row_id="r0", path="state/improvement-queue/r0.yaml", digest="d0", batch_key="code-edit"),),
        batch_sizes={}, source=None, digest="m",
    )
    return gc.compose_grind_script(
        manifest, profile, gp.resolve_appetite(profile, "standard"),
        run_dir=Path("state/queue-grind/improvement/run-1"), agent_type_host=None,
        queue_dirs=["state/improvement-queue"], **REVIEW_KW,
    )


def _typed_chain_script(tmp_path: Path) -> str:
    seg = _segment(tmp_path, "p", [_stage("scout"), _stage("synth", depends_on=["scout"])])
    return compose_chain_script([seg], run_id="r1", agent_type_host=None)


def _rendered(tmp_path: Path, monkeypatch) -> dict[str, str]:
    root = tmp_path / "root"
    root.mkdir()
    return {
        "plan": _plan_script(),
        "ask-unhoisted": _ask_script(root, hoist=False, monkeypatch=monkeypatch),
        "ask-hoisted": _ask_script(root, hoist=True, monkeypatch=monkeypatch),
        "roadmap": _roadmap_script(),
        "reverify": _reverify_script(rerun_tests=True),
        "reverify-no-rerun": _reverify_script(rerun_tests=False),
        "rejudge": _rejudge_script(),
        "deferred-emit": deferred_emit_script.write_deferred_script(root, {"ask": "build it"}).read_text(encoding="utf-8"),
        "fan-launcher": _launcher_script(root),
        "grind": _grind_script(),
        "pipeline-chain": _typed_chain_script(tmp_path),
    }


def test_every_composed_emitter_script_spawns_only_narrow_agents(tmp_path, monkeypatch):
    scripts = _rendered(tmp_path, monkeypatch)
    (tmp_path / "doe").mkdir()
    scripts["pipeline-doe-structured"] = _structured(monkeypatch, tmp_path / "doe")
    offenders = {name: _all_tools_spawns(text) for name, text in scripts.items()}
    assert {n: o for n, o in offenders.items() if o != (0, [])} == {}


def test_the_rendered_scripts_actually_spawn_agents(tmp_path, monkeypatch):
    for name, text in _rendered(tmp_path, monkeypatch).items():
        if name in {"fan-launcher", "deferred-emit"}:
            continue
        assert "agent(" in text, name


@pytest.mark.parametrize(
    ("appended", "expected"),
    [
        ("\nawait agent('stray prompt', { label: 'stray', model: 'sonnet' });\n", (1, [])),
        ("\nawait agent('stray prompt', { label: 'stray', agentType: 'general-purpose', model: 'sonnet' });\n", (1, ["agentType: 'general-purpose'"])),
    ],
    ids=["untyped-call", "general-purpose-call"],
)
def test_an_injected_all_tools_spawn_is_reported(tmp_path, appended, expected):
    script = _plan_script()
    assert _all_tools_spawns(script) == (0, [])
    assert _all_tools_spawns(script + appended) == expected


def test_an_injected_typed_call_is_not_reported():
    script = _plan_script() + "\nawait agent('x', { label: 'x', agentType: 'coordinator:executor', model: 'sonnet' });\n"
    assert _all_tools_spawns(script) == (0, [])


def _bare_general_purpose_constants() -> dict[str, list[int]]:
    paths = [p for sub in ("ops/dispatch_emit", "ops/review_mint") for p in (_REPO / "coordinator_core" / sub).rglob("*.py")]
    paths += [_REPO / "coordinator_core/ops/_research_contract.py", _REPO / "coordinator_core/roadmap/cluster_scout.py"]
    found: dict[str, list[int]] = {}
    for path in paths:
        if "tests" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and node.value == "general-purpose":
                found.setdefault(path.relative_to(_REPO).as_posix(), []).append(node.lineno)
    return found


def test_emitter_source_names_general_purpose_only_where_allowlisted():
    found = _bare_general_purpose_constants()
    assert {rel: lines for rel, lines in found.items() if rel not in _READER_ALLOWLIST} == {}


def test_every_allowlist_entry_is_still_needed_and_carries_a_reason():
    found = _bare_general_purpose_constants()
    assert all(reason.strip() for reason in _READER_ALLOWLIST.values())
    assert sorted(set(_READER_ALLOWLIST) - set(found)) == []
