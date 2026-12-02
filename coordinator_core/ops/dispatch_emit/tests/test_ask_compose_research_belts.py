"""compose_ask_script at default arguments: plugin-declared pre-planning and end-of-run legs, resolved from the repo and installed plugins."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, emit, research_belt_legs as legs, research_belts
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.subagent_sandbox.provision_report import resolve_plugin_root

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PLUGIN_ROOT = resolve_plugin_root()

_STUB_KW = dict(
    wrap_stage=lambda _t: ("  async function planBlitz(args) {\n    return { ready: [] };\n  }", ["Size", "Plan"]),
    plan_blitz_text="stub",
    roadmap_blitz_text="export const meta = { name: 'rb', phases: [{ title: 'Synthesize', detail: 'x' }] };\nreturn {};",
    **REVIEW_KW,
)
_TRIGGERS = [{"kind": "path-segment", "value": "Source"}]


def _plugin(
    root: Path, name: str, *, pre: bool = True, end: bool = True, agents: bool = True, floor: str = "M", triggers: list | None = None
) -> Path:
    plug = root / name
    (plug / "agents").mkdir(parents=True, exist_ok=True)
    if pre:
        (plug / "pre-planning-stage.json").write_text(json.dumps({
            "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{name}:scout",
            "min_sizing": floor, "write_triggers": triggers or _TRIGGERS,
        }), encoding="utf-8")
    if end:
        (plug / "end-of-run-research-check.json").write_text(json.dumps({
            "schema": "plugin-end-of-run-research-check", "schema_version": 1, "selects": f"{name}:checker",
            "min_sizing": "XS", "aligns_against": "research-found-material", "write_triggers": _TRIGGERS,
        }), encoding="utf-8")
    if agents:
        for agent in ("scout", "checker"):
            (plug / "agents" / f"{agent}.md").write_text(f"---\nname: {agent}\nmodel: sonnet\n---\nbody\n", encoding="utf-8")
    return plug


def _compose(
    monkeypatch: pytest.MonkeyPatch, roots: list[Path], *, launcher_child: bool = False, declared: bool = False,
    writes: tuple[str, ...] = ("Source/Hook.cpp",),
) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: declared)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    kw = dict(
        repo_root="REPO", prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=list(writes), launcher_child=launcher_child,
    )
    try:
        return ask_compose.compose_ask_script(**kw)
    except (ask_compose.AskComposeRefused, Exception):
        return ask_compose.compose_ask_script(**kw, **_STUB_KW)


def _compose_default(monkeypatch: pytest.MonkeyPatch, roots: list[Path]) -> str:
    """compose_ask_script with no stub stage, blitz text or review roster, and no fallback to one."""
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    assert _PLUGIN_ROOT, "plugin root did not resolve at import; plan-blitz.mjs is unreachable"
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    return ask_compose.compose_ask_script(
        repo_root=str(_REPO_ROOT), prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False,
    )


def test_default_compose_carries_the_research_leg_regate_and_basis_into_the_plan_author(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose_default(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)])
    assert "async function _beltResearch(" in script
    assert "coordinator:research-specialist" in script
    assert "label: 'research-leg:' + c.id" in script
    assert "{ ...params, answers: true }" in script
    assert "gate.verdict === 'research_leg') gate = await _beltResearch(" in script
    assert re.search(r"const agent = \(p, o\) => _outerAgent\([^\n]*" + re.escape(ask_compose._BELT_PREFIX_JS) + r" \+ p, o\)", script), (
        "the plan-blitz agent scope does not prefix the belt basis onto its prompts"
    )
    assert script.index("_beltLeg('pre-planning'") < script.index("label: 'plan'")
    assert legs.BASIS_SPLICE in script


def test_two_declaring_plugins_both_run_before_plan_author_and_before_landing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    roots = [_plugin(tmp_path, "alpha-plug"), _plugin(tmp_path, "beta-plug")]
    script = _compose(monkeypatch, roots)
    for plugin in ("alpha-plug", "beta-plug"):
        assert f"{plugin}:scout" in script
        assert f"{plugin}:checker" in script
    pre = script.index("_beltLeg('pre-planning'")
    assert pre < script.index("label: 'plan'")
    assert pre < script.index("label: 'apply-rulings'")
    end = script.index("_beltLeg('end-of-run'")
    assert end > script.index("phase('gate')")
    assert end < script.index("dispatch.run_rag_use")
    assert "research_belt: _beltReport" in script


def test_basis_clause_rides_head_planblitz_and_the_roadmap_stage(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug")])
    assert legs.BASIS_SPLICE in script and legs.FOUND_SPLICE in script
    assert script.count(ask_compose._BELT_PREFIX_JS) >= 1
    assert "_beltHeadText()" in script


def test_a_missing_agent_is_kept_so_the_leg_halts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", agents=False)])
    assert "missing: true" in script
    assert "agent_missing" in script


def test_no_declaration_leaves_the_script_free_of_the_feature(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "inert-plug", pre=False, end=False)])
    assert "_belt" not in script
    assert "research_belt" not in script


def test_size_floor_is_run_time_and_a_declared_ue_repo_ignores_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plain = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", floor="M")])
    assert '"alpha-plug": {"any_size": false, "min_sizing": "M"}' in plain
    declared = _compose(
        monkeypatch, [_plugin(tmp_path, "alpha-plug", floor="M", triggers=[{"kind": "ue-territory"}])], declared=True,
        writes=("Plugins/Hook/Hook.cpp",),
    )
    assert '"alpha-plug": {"any_size": true, "min_sizing": "M"}' in declared


def test_staged_twin_rebuilds_the_block_from_the_gate_without_spawning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)], launcher_child=True)
    legs_at = [m.start() for m in re.finditer(r"'pre-planning',\s*\w+\(\[", script)]
    assert len(legs_at) == 2
    twin, run = (script[legs_at[0] : legs_at[0] + 3000], script[legs_at[1] : legs_at[1] + 3000])
    assert re.search(r"spawn:\s*false", twin) and not re.search(r"spawn:\s*false", run)
    assert re.search(r"spawn:\s*true", run)
    assert "_STAGED_RESUME" in script[legs_at[0] - 260 : legs_at[0]]


@pytest.mark.parametrize("launcher_child", [False, True])
def test_a_gate_resume_plan_selects_the_non_spawning_twin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launcher_child: bool) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)], launcher_child=launcher_child)
    legs_at = [m.start() for m in re.finditer(r"'pre-planning',\s*\w+\(\[", script)]
    assert len(legs_at) == 2
    twin, run = (script[legs_at[0] : legs_at[0] + 3000], script[legs_at[1] : legs_at[1] + 3000])
    assert re.search(r"spawn:\s*false", twin) and re.search(r"spawn:\s*true", run) and not re.search(r"spawn:\s*false", run)
    cond = re.sub(r"\s+", "", script[legs_at[0] - 400 : legs_at[0]])
    assert "(_gate.resume_plan&&_gate.resume_plan!==null)){" in cond
    assert ("if((_STAGED_RESUME)||(_gate.resume_plan" in cond) is launcher_child


def test_belt_leg_lines_wraps_the_provider_array_and_refuses_a_leg_without_it() -> None:
    provs = [{"plugin": "alpha-plug", "agent_type": "alpha-plug:scout", "model": "sonnet", "min_sizing": "M", "any_size": False}]
    leg = legs.pre_planning_leg_js(provs, repo_root="REPO", ask_text="x")
    wrapped = "\n".join(ask_compose._belt_leg_lines(leg, provs))
    assert "_beltPick(" in wrapped
    with pytest.raises(ValueError):
        ask_compose._belt_leg_lines(["const x = 1;"], provs)
