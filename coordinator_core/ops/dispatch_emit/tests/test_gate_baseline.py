"""Row-gate baseline: each distinct gate command runs once at run_base before any row, and
its recorded errors reach the gated rows' briefs."""

from __future__ import annotations

from pathlib import Path

from coordinator_core.ops.dispatch_emit.emit import compose_script, derive_plan_context
from coordinator_core.ops.dispatch_emit.wave_map import WaveRow
from coordinator_core.session.record_homes import record_path
from coordinator_core.ops._workflow_contract import Severity, run_checks

from .conftest import REVIEW_KW

_GATE = "row_build_gate:\n  - when: {surface_glob: '**/*.ts'}\n    command: 'tsc --noEmit'\n"


def _ctx(frontmatter=_GATE):
    text = f"---\ntitle: P\n{frontmatter}---\n\n# P\n\n## Goal\n\nG.\n\n## Tasks\n\nx\n"
    return derive_plan_context(text, fallback_title="p")


def _row(row_id, path, deps=()):
    return WaveRow(
        id=row_id, title=f"t-{row_id}", surface="s", writes=[path], reads=[],
        depends_on=list(deps), body=f"Spec: docs/plans/p.md ({row_id})\nSummary: x.\n",
    )


def _compose(rows, *, predispatch=True, ctx=None):
    return compose_script(
        [rows], name="wf", description="d",
        plan_path=Path(record_path(".", "mise-inventory", "x.spine.md")).as_posix(),
        predispatch=predispatch, review_specs=[], plan_context=ctx or _ctx(), **REVIEW_KW,
    )


def test_one_baseline_agent_per_distinct_command_before_the_first_row():
    script = _compose([_row("A", "a.ts"), _row("B", "b.ts")])
    assert script.count("label: 'gatebase:") == 1
    assert script.index("label: 'gatebase:0'") < script.index("_rows['A'] = _runRow(")
    assert "Gate baseline. Run this build-gate command ONCE" in script
    assert "row_build_gate red at run_base" in script


def test_every_gatebase_leg_runs_on_the_haiku_pinned_test_runner():
    script = _compose([_row("A", "a.ts")])
    legs = [s for s in script.split("agent(")[1:] if "label: 'gatebase:" in s.split("schema:")[0]]
    assert legs
    for leg in legs:
        opts = leg.split("label: 'gatebase:")[1].split("schema:")[0]
        assert "agentType: 'coordinator:test-runner'" in opts
        assert "model: 'haiku'" in opts
        assert "model: 'sonnet'" not in opts


def test_gated_row_brief_reads_the_baseline_at_runtime():
    script = _compose([_row("A", "a.ts")])
    assert '_gateBaselineText(["tsc --noEmit"])' in script
    assert "adds no NEW error" in script or "no NEW error" in script
    assert "gate-blocker: outside-footprint" in script
    assert "gate-blocker: guard-denied: <command> (<guard>): <deny text>" in script
    assert "second line of your reply" in script
    assert "second line of the reply" in script


def test_ungated_row_with_plan_context_still_carries_the_gate_owed_reply_line():
    # A plan-context row owes the reply line even with no gate command: the
    # line is keyed on plan_context presence, not on a resolved gate.
    script = _compose([_row("A", "a.py")])
    assert "second line of the reply" in script


def test_ungated_row_without_plan_context_has_no_gate_owed_line():
    script = compose_script(
        [[_row("A", "a.py")]], name="wf", description="d",
        plan_path=Path(record_path(".", "mise-inventory", "x.spine.md")).as_posix(),
        predispatch=True, review_specs=[], plan_context=None, **REVIEW_KW,
    )
    assert "second line of the reply" not in script


def test_ungated_plan_emits_no_baseline_machinery():
    script = _compose([_row("A", "a.py")])
    assert "gatebase" not in script
    assert "_gateBaselineText" not in script


def test_without_predispatch_the_helper_exists_but_no_baseline_runs():
    script = _compose([_row("A", "a.ts")], predispatch=False)
    assert "const _gateBase = {};" in script
    assert "label: 'gatebase:" not in script


def test_baseline_script_passes_the_workflow_contract_checks():
    findings = run_checks(_compose([_row("A", "a.ts")]))
    assert not [f for f in findings if f.severity == Severity.ERROR], findings


_PLUGIN_BUILD = "scripts/build-plugin.ps1 -EngineVersion 5.8 -Plugins A,B"


def _gate_for(command):
    return _ctx(f"row_build_gate:\n  - when: {{surface_glob: '**/*.ts'}}\n    command: '{command}'\n")


def test_heavy_admission_gated_gate_command_gets_no_baseline_agent():
    heavy = _compose([_row("A", "a.ts")], ctx=_gate_for(_PLUGIN_BUILD))
    assert "gatebase" not in heavy
    assert "Gate baseline. Run this build-gate command" not in heavy
    assert _PLUGIN_BUILD in heavy  # rows still carry the plain gate rule
    light = _compose([_row("A", "a.ts")], ctx=_gate_for("npx tsc --noEmit"))
    assert light.count("label: 'gatebase:") == 1
