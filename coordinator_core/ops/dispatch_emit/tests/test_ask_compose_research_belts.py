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
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    kw = dict(
        repo_root="REPO", prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=list(writes), launcher_child=launcher_child, staged_out={},
    )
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


def test_default_compose_carries_the_basis_pointer_into_the_plan_author_with_no_in_script_gate(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose_default(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)])
    for token in ("_beltGate", "_beltResearch", "research-belt-gate", "research-leg:"):
        assert token not in script, token
    gate_calls = re.findall(r"engineOp\('dispatch\.research_belt_gate',[^\n]*", script)
    assert len(gate_calls) == 1 and "publish_staged: true" in gate_calls[0] and "alpha-plug" in gate_calls[0]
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
    assert not re.search(r"\b_belt", script)
    assert "dispatch.research_belt_gate" not in script
    assert "research_belt:" not in script


def test_size_floor_is_run_time_and_a_declared_ue_repo_ignores_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    plain = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", floor="M")])
    assert '"alpha-plug": {"any_size": false, "min_sizing": "M"}' in plain
    declared = _compose(
        monkeypatch, [_plugin(tmp_path, "alpha-plug", floor="M", triggers=[{"kind": "ue-territory"}])], declared=True,
        writes=("Plugins/Hook/Hook.cpp",),
    )
    assert '"alpha-plug": {"any_size": true, "min_sizing": "M"}' in declared


def test_staged_twin_is_the_same_leg_with_spawning_switched_off_by_the_staged_resume(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)], launcher_child=True)
    legs_at = [m.start() for m in re.finditer(r"'pre-planning',\s*\w+\(\[", script)]
    assert len(legs_at) == 1
    leg = script[legs_at[0] : legs_at[0] + 3000]
    assert re.search(r"spawn:\s*!\(\(_STAGED_RESUME\)", leg)


@pytest.mark.parametrize("launcher_child", [False, True])
def test_a_gate_resume_plan_switches_spawning_off(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launcher_child: bool) -> None:
    script = _compose(monkeypatch, [_plugin(tmp_path, "alpha-plug", end=False)], launcher_child=launcher_child)
    legs_at = [m.start() for m in re.finditer(r"'pre-planning',\s*\w+\(\[", script)]
    assert len(legs_at) == 1
    cond = re.sub(r"\s+", "", script[legs_at[0] : legs_at[0] + 3000])
    assert "spawn:!(" in cond and "(_gate.resume_plan&&_gate.resume_plan!==null)" in cond
    assert ("spawn:!((_STAGED_RESUME)||(_gate.resume_plan" in cond) is launcher_child


@pytest.mark.parametrize("launcher_child", [False, True])
@pytest.mark.parametrize(
    "marker",
    [
        {"status": "halted", "halted": "research_belt", "cause": "ue_bands_unsearched"},
        {"status": "resumed", "halted": "refusal", "reason": "stage refused: x (cause ue_bands_unsearched)"},
    ],
)
def test_prior_belt_refusal_halt_forces_pre_planning_spawn_even_on_staged_or_resume_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, launcher_child: bool, marker: dict
) -> None:
    repo = tmp_path / "repo"
    run_dir = repo / "state" / "warp" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug", end=False)])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    script = ask_compose.compose_ask_script(
        repo_root=str(repo), prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=launcher_child, staged_out={}, **_STUB_KW,
    )
    legs_at = [m.start() for m in re.finditer(r"'pre-planning',\s*\w+\(\[", script)]
    assert len(legs_at) == 1
    leg = script[legs_at[0] : legs_at[0] + 3000]
    assert re.search(r"spawn:\s*true\b", leg)
    assert "spawn: !(" not in leg


@pytest.mark.parametrize(
    "marker",
    [
        {"status": "halted", "halted": "ledger-check", "reason": "row R1 open"},
        {"status": "halted", "halted": "research_belt", "slot": "end-of-run", "cause": "alignment_finding"},
    ],
)
def test_unrelated_later_halt_keeps_pre_planning_spawn_gated_on_resume_plan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: dict
) -> None:
    repo = tmp_path / "repo"
    run_dir = repo / "state" / "warp" / "run-1"
    run_dir.mkdir(parents=True)
    (run_dir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug", end=False)])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    script = ask_compose.compose_ask_script(
        repo_root=str(repo), prompt="wire the grapple hook", sizing_rel=None, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=True, staged_out={}, **_STUB_KW,
    )
    legs_at = [m.start() for m in re.finditer(r"'pre-planning',\s*\w+\(\[", script)]
    assert len(legs_at) == 1
    cond = re.sub(r"\s+", "", script[legs_at[0] : legs_at[0] + 3000])
    assert "spawn:!((_STAGED_RESUME)||(_gate.resume_plan" in cond


def test_belt_leg_lines_wraps_the_provider_array_and_refuses_a_leg_without_it() -> None:
    provs = [{"plugin": "alpha-plug", "agent_type": "alpha-plug:scout", "model": "sonnet", "min_sizing": "M", "any_size": False}]
    leg = legs.pre_planning_leg_js(provs, repo_root="REPO", ask_text="x")
    wrapped = "\n".join(ask_compose._belt_leg_lines(leg, provs))
    assert "_beltPick(" in wrapped
    with pytest.raises(ValueError):
        ask_compose._belt_leg_lines(["const x = 1;"], provs)


def _sizing_doc(rows: list[dict], intent: str = "") -> dict:
    return {"intent": intent, "requirement_register": {"rows": rows}}


def test_sizing_belt_ask_prefers_pm_verbatims_then_intent_then_blank(monkeypatch: pytest.MonkeyPatch) -> None:
    pm = {"id": "R1", "source_text": " the PM words ", "anchor": "pm_verbatims"}
    for doc, want in (
        (_sizing_doc([pm], intent="authored intent"), "the PM words"),
        (_sizing_doc([], intent="authored intent"), "authored intent"),
        (_sizing_doc([]), ""),
    ):
        monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_a, _d=doc: _d)
        assert ask_compose._sizing_belt_ask("REPO", "s.yaml") == want
    assert ask_compose._sizing_belt_ask("REPO", None) == ""


def test_sizing_only_compose_hands_the_sizing_words_to_the_pre_planning_leg(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "_sizing_belt_ask", lambda *_: "sizing-borne PM words")
    seen: list[str] = []
    real = legs.pre_planning_leg_js

    def _record(*a, **k):
        seen.append(k["ask_text"])
        return real(*a, **k)

    monkeypatch.setattr(legs, "pre_planning_leg_js", _record)
    kw = dict(repo_root="REPO", prompt="", sizing_rel="state/sizings/s.yaml", run_id="run-1", session_id=None,
              script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False)
    ask_compose.compose_ask_script(**kw, **_STUB_KW)
    assert seen and set(seen) == {"sizing-borne PM words"}


_TERSE_INTENT = "then WORK ON IT NOW"
_WORK_ROW = {"id": "R9", "source_text": "grade the pico fixed store blind against the recorded evidence", "anchor": "registered"}


def _routed_sizing(intent: str = _TERSE_INTENT, rows: list[dict] | None = None) -> dict:
    return {
        "intent": intent,
        "exit_criterion": {"statement": "blind grading verdict recorded for the fixed store"},
        "requirement_register": {"rows": [_WORK_ROW] if rows is None else rows},
    }


def _compose_sizing_only(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sizing: dict) -> tuple[list[str], list[str]]:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_a, **_k: sizing)
    pre: list[str] = []
    end: list[str] = []
    real_pre, real_end = legs.pre_planning_leg_js, legs.end_of_run_leg_js

    def _pre(*a, **k):
        pre.append(k["ask_text"])
        return real_pre(*a, **k)

    def _end(*a, **k):
        end.append(k["ask_text"])
        return real_end(*a, **k)

    monkeypatch.setattr(legs, "pre_planning_leg_js", _pre)
    monkeypatch.setattr(legs, "end_of_run_leg_js", _end)
    kw = dict(repo_root="REPO", prompt="", sizing_rel="state/sizings/s.yaml", run_id="run-1", session_id=None,
              script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False)
    ask_compose.compose_ask_script(**kw, **_STUB_KW)
    return pre, end


def test_routed_sizing_provider_ask_carries_the_original_steering_text_and_the_bounded_work_context_in_both_builders(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pre, end = _compose_sizing_only(monkeypatch, tmp_path, _routed_sizing())
    assert pre and end
    for ask in pre + end:
        assert ask.startswith(_TERSE_INTENT), ask
        assert "sizing work context:" in ask
        assert _WORK_ROW["source_text"] in ask
        assert "blind grading verdict recorded for the fixed store" in ask
        assert legs.BLANK_ASK_NOTE not in ask
    assert len(set(pre + end)) == 1


def test_routed_sizing_provider_prompt_text_reaches_the_composed_script_not_the_blank_note(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_a, **_k: _routed_sizing())
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt="", sizing_rel="state/sizings/s.yaml", run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False, **_STUB_KW,
    )
    assert script.count(_WORK_ROW["source_text"]) >= 2
    assert legs.BLANK_ASK_NOTE not in script


def test_a_given_prompt_with_no_sizing_is_the_whole_ask() -> None:
    ask = ask_compose._belt_provider_ask("REPO", "the fresh ask", None, None)
    assert ask == "the fresh ask"


def test_over_cap_sizing_keeps_the_work_context_inside_the_provider_ask_cap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    rows = [{"id": f"R{i}", "source_text": f"work item {i} " + "w" * 600, "anchor": "registered"} for i in range(8)]
    pre, end = _compose_sizing_only(monkeypatch, tmp_path, _routed_sizing(intent="long steering " + "s" * 5000, rows=rows))
    for ask in pre + end:
        assert ask.startswith("long steering ")
        assert "sizing work context:" in ask and "blind grading verdict recorded for the fixed store" in ask
        assert len(ask) <= legs.ASK_PROMPT_CHAR_CAP
        assert legs._bounded_ask(ask) == ask


_NAMED_WORK = "grade the pico fixed store blind against the recorded evidence"


@pytest.mark.parametrize(
    "size, intent, extra_rows",
    [
        ("short", _TERSE_INTENT, 0),
        ("full", _TERSE_INTENT, 3),
        ("over-cap", "long steering " + "s" * 6000, 8),
    ],
)
def test_terse_or_long_intent_sizing_provider_prompts_carry_the_steering_head_and_the_named_work_sentence_at_every_size(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, size: str, intent: str, extra_rows: int
) -> None:
    rows = [{"id": "R9", "source_text": _NAMED_WORK + " " + "x" * 200, "anchor": "registered"}] + [
        {"id": f"R{i}", "source_text": f"extra work item {i} " + "w" * 600, "anchor": "registered"} for i in range(extra_rows)
    ]
    pre, end = _compose_sizing_only(monkeypatch, tmp_path, _routed_sizing(intent=intent, rows=rows))
    assert pre and end, size
    for ask in pre + end:
        assert ask.startswith(intent[:200]), (size, ask[:80])
        assert "sizing work context:" in ask
        assert _NAMED_WORK in ask, size
        assert "blind grading verdict recorded for the fixed store" in ask, size
        assert legs.BLANK_ASK_NOTE not in ask
        assert len(ask) <= legs.ASK_PROMPT_CHAR_CAP
        assert legs._bounded_ask(ask) == ask


def test_sizing_without_recorded_work_beyond_its_steering_adds_no_context_block(monkeypatch: pytest.MonkeyPatch) -> None:
    sizing = {"intent": "only steering", "requirement_register": {"rows": []}}
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_a, **_k: sizing)
    assert ask_compose._belt_provider_ask("REPO", "", None, "s.yaml") == "only steering"
    assert ask_compose._belt_provider_ask("REPO", "", None, None) == ""


@pytest.mark.parametrize("ue", [True, False])
def test_blank_ask_pre_planning_prompt_demands_ue_store_query_only_for_a_declared_ue_repo(
    monkeypatch: pytest.MonkeyPatch, ue: bool
) -> None:
    monkeypatch.setattr("coordinator_core.ue_project_detection.declared_ue", lambda _root: ue)
    prompt = legs._pre_prompt_js("REPO", "", "RUNDIR")
    assert ("ue-store-queries.json" in prompt) is ue
    assert ("a miss is a result, never a reason to ABSTAIN" in prompt) is ue
    assert "ask: " in prompt
    kept = legs._pre_prompt_js("REPO", "the task text", "RUNDIR")
    assert "the task text" in kept


def _compose_blank_ask(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ue: bool, prompt: str) -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: ue)
    monkeypatch.setattr("coordinator_core.ue_project_detection.declared_ue", lambda _root: ue)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "load_sizing_effective", lambda *_a, **_k: {})
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    staged: dict = {}
    script = ask_compose.compose_ask_script(
        repo_root="REPO", prompt=prompt, sizing_rel=None if prompt else "state/sizings/s.yaml", run_id="run-1",
        session_id=None, script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False, staged_out=staged, **_STUB_KW,
    )
    return script + "\n" + "\n".join(str(v) for v in staged.values())


@pytest.mark.parametrize("ue", [True, False])
def test_composed_blank_ask_script_orders_ue_store_query_and_miss_envelope_record_only_for_a_declared_ue_repo(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ue: bool
) -> None:
    script = _compose_blank_ask(monkeypatch, tmp_path, ue, "")
    assert ("ue-store-queries.json" in script) is ue
    assert ("empty or miss envelopes included" in script) is ue
    assert (legs.BLANK_ASK_NOTE in script) is True


def test_composed_pre_planning_prompt_keeps_the_task_text_beside_the_ue_store_query_duty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _compose_blank_ask(monkeypatch, tmp_path, True, "wire the grapple hook")
    assert "wire the grapple hook" in script
    assert "ue-store-queries.json" in script
    assert legs.BLANK_ASK_NOTE not in script


def _no_change_re() -> re.Pattern[str]:
    body, flags = ask_compose._NO_CHANGE_REPLY_JS[1:].rsplit("/", 1)
    return re.compile(body, (re.I if "i" in flags else 0) | (re.M if "m" in flags else 0))


@pytest.mark.parametrize("reply", [
    "I made no changes; the row was already served.",
    "- Produced no edits",
    "Nothing to change here.",
    "Files changed: none",
])
def test_no_change_reply_regex_matches_a_reply_that_records_no_change(reply: str) -> None:
    assert _no_change_re().search(reply)


def test_no_change_reply_regex_ignores_prose_that_only_mentions_it() -> None:
    reply = "DONE: r1\nImplemented the parser, which now ships a path with no change to callers.\nFiles changed: a.py"
    assert not _no_change_re().search(reply)


def test_row_body_reader_fragment_reads_no_sizing_binding() -> None:
    """The only ask_compose fragment an inventory script embeds must not read `_sizingRel`, so it needs no per-plan sizing."""
    ref = {"path": "docs/plans/p.md", "sha256": "0" * 64, "parts": []}
    js = ask_compose.row_body_reader_js(ref)
    assert "_sizingRel" not in js
    assert "_sizingByPlan" not in js


def _refire_script(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, found_sizing: str | None, seed=None) -> str:
    repo = tmp_path / "repo"
    sizing_rel = "state/sizings/s.yaml"
    (repo / "state" / "sizings").mkdir(parents=True)
    (repo / "docs" / "plans").mkdir(parents=True)
    (repo / sizing_rel).write_text("estimate:\n  tshirt: M\nplan: docs/plans/p.md\n", encoding="utf-8")
    (repo / "docs" / "plans" / "p.md").write_text("---\ntitle: p\n---\n# p\n", encoding="utf-8")
    run_dir = repo / "state" / "warp" / "run-0"
    run_dir.mkdir(parents=True)
    if found_sizing is not None:
        doc = {"findings": [], "thin_corpus": [], "sizing": found_sizing}
        (run_dir / "research-found-material.json").write_text(json.dumps(doc), encoding="utf-8")
    if seed is not None:
        seed(run_dir)
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug", end=False)])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.setattr(ask_compose, "_known_arm", lambda *_: "m_plus")
    monkeypatch.setattr(ask_compose, "stale_resume_plan", lambda *_: None)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    return ask_compose.compose_ask_script(
        repo_root=str(repo), prompt=None, sizing_rel=sizing_rel, run_id="run-1", session_id=None,
        script_path="x.mjs", writes=["Source/Hook.cpp"], launcher_child=False, staged_out={}, prior_run_ids=["run-0"], **_STUB_KW,
    )


def _pre_cond(script: str) -> str:
    at = [m.start() for m in re.finditer(r"'pre-planning',\s*\w+\(\[", script)]
    assert len(at) == 1
    return re.sub(r"\s+", "", script[at[0] : at[0] + 3000])


def test_refire_with_recorded_research_for_the_same_sizing_skips_the_belt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cond = _pre_cond(_refire_script(monkeypatch, tmp_path, found_sizing="state/sizings/s.yaml"))
    assert "spawn:!(true||" in cond


@pytest.mark.parametrize("found_sizing", [None, "state/sizings/other.yaml"])
def test_first_fire_or_changed_sizing_still_runs_the_belt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, found_sizing: str | None) -> None:
    cond = _pre_cond(_refire_script(monkeypatch, tmp_path, found_sizing=found_sizing))
    assert "spawn:!(true||" not in cond

_OPEN_KEYS = ("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb")


def _seed_open_commissions_halt(*, answered: tuple[str, ...], marker: dict | None | str = "open"):
    """A predecessor that halted on open commissions G1 and D2: pre-planning found material, issued.json, answers for `answered` keys."""

    def seed(run_dir: Path) -> None:
        pre = run_dir / "pre-planning" / "alpha-plug"
        pre.mkdir(parents=True)
        (pre / "research-found-material.json").write_text(
            json.dumps({"findings": [], "thin_corpus": [], "sizing": "state/sizings/s.yaml"}), encoding="utf-8"
        )
        if marker == "open":
            doc = {"status": "halted", "halted": "refusal",
                   "reason": "stage refused: research belt commissions still need answers (alpha-plug/G1 alpha-plug/D2)"}
        else:
            doc = marker
        if doc is not None:
            (run_dir / "halted.json").write_text(json.dumps(doc), encoding="utf-8")
        else:
            (run_dir / "run-stage.json").write_text(json.dumps({"stage": "minted"}), encoding="utf-8")
        leg = run_dir / "pre-planning" / "research-leg"
        (leg / "by-question").mkdir(parents=True)
        (leg / "issued.json").write_text(json.dumps(dict(zip(("alpha-plug/G1", "alpha-plug/D2"), _OPEN_KEYS))), encoding="utf-8")
        for key in answered:
            (leg / "by-question" / f"{key}.json").write_text(
                json.dumps({"schema": "research-answer", "commission_id": "x", "answer": "yes", "cites": ["docs/a.md"]}),
                encoding="utf-8",
            )

    return seed


def test_refusal_halt_with_every_commission_answered_skips_the_belt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _refire_script(monkeypatch, tmp_path, found_sizing=None, seed=_seed_open_commissions_halt(answered=_OPEN_KEYS))
    assert "spawn:!(true||" in _pre_cond(script)


def test_refusal_halt_with_a_commission_unanswered_still_runs_the_belt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    script = _refire_script(monkeypatch, tmp_path, found_sizing=None, seed=_seed_open_commissions_halt(answered=_OPEN_KEYS[:1]))
    assert "spawn:!(true||" not in _pre_cond(script)


def test_a_rearmed_predecessor_with_no_halted_marker_and_every_commission_answered_skips_the_belt(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    script = _refire_script(monkeypatch, tmp_path, found_sizing=None, seed=_seed_open_commissions_halt(answered=_OPEN_KEYS, marker=None))
    assert "spawn:!(true||" in _pre_cond(script)


@pytest.mark.parametrize(
    "marker",
    [
        {"status": "superseded", "halted": "refusal", "reason": "research belt commissions still need answers"},
        {"status": "halted", "halted": "refusal", "reason": "stage refused: boom"},
    ],
)
def test_an_incompatible_halted_marker_still_runs_the_belt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: dict) -> None:
    script = _refire_script(monkeypatch, tmp_path, found_sizing=None, seed=_seed_open_commissions_halt(answered=_OPEN_KEYS, marker=marker))
    assert "spawn:!(true||" not in _pre_cond(script)
