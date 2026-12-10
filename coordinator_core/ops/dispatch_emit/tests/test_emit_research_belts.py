"""emit_script: plugin-declared pre-planning and end-of-run legs in the plan-emitted execution script, resolved inside emit_script itself."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import cli as cli_module
from coordinator_core.ops.dispatch_emit import emit, research_belt_legs as legs, research_belts
from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.dispatch_emit.commit_request import MARKER_PREFIX
from coordinator_core.ops.dispatch_emit.spine_read import read_spine

from .conftest import REVIEW_KW

_PLAN_REL = "docs/plans/p.md"
_SIZING_REL = "state/sizings/s.yaml"
_UE = [{"kind": "ue-territory"}]
_SEG = [{"kind": "path-segment", "value": "Source"}]


def _plugin(root: Path, name: str, *, floor: str = "M", triggers: list | None = None, agents: bool = True, end: bool = True) -> Path:
    plug = root / name
    (plug / "agents").mkdir(parents=True, exist_ok=True)
    (plug / "pre-planning-stage.json").write_text(json.dumps({
        "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{name}:scout",
        "min_sizing": floor, "write_triggers": triggers or _SEG,
    }), encoding="utf-8")
    if end:
        (plug / "end-of-run-research-check.json").write_text(json.dumps({
            "schema": "plugin-end-of-run-research-check", "schema_version": 1, "selects": f"{name}:checker",
            "min_sizing": floor, "aligns_against": "research-found-material", "write_triggers": triggers or _SEG,
        }), encoding="utf-8")
    if agents:
        for agent in ("scout", "checker"):
            (plug / "agents" / f"{agent}.md").write_text(f"---\nname: {agent}\nmodel: sonnet\n---\nbody\n", encoding="utf-8")
    return plug


def _repo(tmp_path: Path, *, tshirt: str = "M", write: str = "Source/Hook.cpp", sizing: bool = True) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    plan = repo / _PLAN_REL
    plan.parent.mkdir(parents=True)
    sizing_line = f"sizing_object: {_SIZING_REL}\n" if sizing else ""
    plan.write_text(
        f"---\ntitle: grapple hook\n{sizing_line}---\n\n# p\n\n## Tasks\n\n```yaml plan-tasks\n"
        f"- id: C1\n  title: hook\n  change_kind: code-edit\n  surface: x\n  writes:\n    - {write}\n  body: |\n    Do it.\n"
        f"- id: C2\n  title: more\n  change_kind: code-edit\n  surface: x\n  writes:\n    - Source/More.cpp\n  body: |\n    Do more.\n"
        "```\n",
        encoding="utf-8",
    )
    (repo / _SIZING_REL).parent.mkdir(parents=True)
    (repo / _SIZING_REL).write_text(f"estimate:\n  tshirt: {tshirt}\n", encoding="utf-8")
    return repo


def _emit(monkeypatch: pytest.MonkeyPatch, repo: Path, roots: list[Path], *, declared: bool = False, script_path: str | None = "state/warp/run-9.workflow.mjs") -> str:
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: declared)
    return emit.emit_script(repo / _PLAN_REL, repo_root=repo, script_path=script_path, findings_out=[], **REVIEW_KW)


def _pre_spawn(script: str) -> str:
    return re.search(r"await _beltLeg\('pre-planning'.*?phase: '[^']*', spawn: (true|false)", script, re.S).group(1)


def test_both_providers_run_before_the_first_row_and_the_end_leg_runs_before_the_marker(monkeypatch, tmp_path):
    repo = _repo(tmp_path)
    script = _emit(monkeypatch, repo, [_plugin(tmp_path, "alpha-plug"), _plugin(tmp_path, "beta-plug")])
    for plugin in ("alpha-plug", "beta-plug"):
        assert f"{plugin}:scout" in script and f"{plugin}:checker" in script
    pre, end = script.index("await _beltLeg('pre-planning'"), script.index("await _beltLeg('end-of-run'")
    assert pre < script.index("const _rows = {};") < re.search(r"_rows\[[^\]]*C1[^\]]*\] = _runRow\(", script).start() < end
    assert end < script.index(MARKER_PREFIX)
    assert "const _runId = 'run-9';" in script
    assert f"const _sizingRel = '{_SIZING_REL}';" in script
    assert 'const _changedPaths = ["Source/Hook.cpp", "Source/More.cpp"];' in script
    assert ", spawn: true }" in script
    assert "'pre-planning-research'" in script and "'end-of-run-research'" in script


def test_every_row_brief_carries_the_basis_and_found_material_blocks(monkeypatch, tmp_path):
    script = _emit(monkeypatch, _repo(tmp_path), [_plugin(tmp_path, "alpha-plug")])
    carried = f"{legs.BASIS_SPLICE} + {legs.FOUND_SPLICE}"
    assert script.count(carried) >= 1


def test_a_belt_halt_skips_the_rows_review_and_test_legs(monkeypatch, tmp_path):
    script = _emit(monkeypatch, _repo(tmp_path), [_plugin(tmp_path, "alpha-plug")])
    assert "if (_halted) {\n      _notStarted.push(id);" in script
    assert "Object.defineProperty(_halted, 'toString'" in script
    assert script.index("await _beltLeg('end-of-run'") < script.index("  if (!_halted) {\n")


def test_a_missing_agent_is_kept_so_the_leg_halts(monkeypatch, tmp_path):
    script = _emit(monkeypatch, _repo(tmp_path), [_plugin(tmp_path, "alpha-plug", agents=False)])
    assert "missing: true" in script and "agent_missing" in script


def test_no_matching_declaration_leaves_the_bytes_unchanged(monkeypatch, tmp_path):
    repo = _repo(tmp_path)
    inert = _emit(monkeypatch, repo, [_plugin(tmp_path, "inert-plug", triggers=[{"kind": "path-segment", "value": "Nowhere"}])])
    assert "_belt" not in inert and "research_belt" not in inert
    monkeypatch.setattr(emit, "resolve_plan_belts", lambda *a, **k: None)
    assert emit.emit_script(repo / _PLAN_REL, repo_root=repo, script_path="state/warp/run-9.workflow.mjs", findings_out=[], **REVIEW_KW) == inert


def test_size_floor_skips_an_undeclared_repo_and_a_declared_ue_repo_ignores_it(monkeypatch, tmp_path):
    roots = [_plugin(tmp_path, "alpha-plug", floor="M", triggers=_UE)]
    below = _repo(tmp_path, tshirt="XS", write="Plugins/Hook/Hook.cpp")
    assert "await _beltLeg(" not in _emit(monkeypatch, below, roots, declared=False)
    assert "await _beltLeg('pre-planning'" in _emit(monkeypatch, below, roots, declared=True)
    at_floor = _repo(tmp_path / "m", tshirt="M", write="Plugins/Hook/Hook.cpp")
    assert "await _beltLeg('pre-planning'" in _emit(monkeypatch, at_floor, roots, declared=False)


def test_found_material_already_in_the_run_dir_gates_without_spawning(monkeypatch, tmp_path):
    repo = _repo(tmp_path)
    roots = [_plugin(tmp_path, "alpha-plug")]
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "true"
    run_dir = repo / "state" / "warp" / "run-9"
    run_dir.mkdir(parents=True)
    (run_dir / "research-found-material.json").write_text(json.dumps({"findings": [{"cite": "x"}]}), encoding="utf-8")
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "false"
    (run_dir / "research-found-material.json").write_text(json.dumps({"findings": [], "thin_corpus": []}), encoding="utf-8")
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "false"
    (run_dir / "research-found-material.json").write_text("{}", encoding="utf-8")
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "true"
    (run_dir / "research-found-material.json").write_text("[]", encoding="utf-8")
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "true"
    (run_dir / "research-found-material.json").write_text("not json", encoding="utf-8")
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "true"


@pytest.mark.parametrize(
    "marker",
    [
        {"status": "halted", "halted": "research_belt", "cause": "ue_bands_unsearched"},
        {"status": "resumed", "halted": "research_belt", "cause": "ue_bands_unsearched"},
        {"status": "halted", "halted": "research_belt", "cause": "output_malformed"},
        {"status": "halted", "halted": "research_belt", "cause": "output_missing"},
        {"status": "halted", "halted": "research_belt", "cause": "agent_failed"},
        {"status": "halted", "halted": "research_belt", "cause": "agent_missing"},
        {"status": "halted", "halted": "research_belt", "cause": "declaration_missing"},
        {
            "status": "halted",
            "halted": "refusal",
            "reason": "stage refused: example-retrieval-repo-ue-addon: thin_corpus lacks band proof (cause ue_bands_unsearched)",
        },
        {
            "status": "resumed",
            "halted": "refusal",
            "reason": "stage refused: pre-planning failed (research_belt cause output_malformed)",
        },
    ],
)
def test_belt_refusal_halt_refire_ignores_stale_found_material_and_forces_pre_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: dict
) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_compose import PRE_RUN

    repo = _repo(tmp_path)
    roots = [_plugin(tmp_path, "alpha-plug")]
    run_dir = repo / "state" / "warp" / "run-9"
    run_dir.mkdir(parents=True)
    (run_dir / "research-found-material.json").write_text(
        json.dumps({"findings": [], "thin_corpus": [{"topic": "x", "owner": "p", "note": "n"}]}),
        encoding="utf-8",
    )
    (run_dir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    assert emit._found_material_present(repo, "run-9") is False
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    belts = emit.resolve_plan_belts(
        (repo / _PLAN_REL).read_text(encoding="utf-8"),
        repo,
        plan_path=_PLAN_REL,
        script_path="state/warp/run-9.workflow.mjs",
    )
    assert belts is not None and belts.pre_mode == PRE_RUN
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "true"


@pytest.mark.parametrize(
    "marker",
    [
        {"status": "halted", "halted": "ledger-check", "reason": "row R1 open"},
        {"status": "resumed", "halted": "ledger-check", "reason": "row R1 open"},
        {"status": "halted", "halted": "review_blocked", "reason": "reviewer blocked"},
        {"status": "halted", "halted": "criterion_not_met", "reason": "falsifier red"},
        {"status": "halted", "halted": "usage_limit", "reason": "quota reached"},
        {"status": "halted", "halted": "refusal", "reason": "stage refused: boom"},
        {"status": "halted", "halted": "research_belt", "slot": "end-of-run", "cause": "alignment_finding"},
        {"status": "halted", "halted": "research_belt", "slot": "end-of-run", "cause": "output_missing"},
        {"status": "halted", "halted": "research_belt", "cause": "alignment_finding"},
        {"status": "landed", "halted": "research_belt", "cause": "ue_bands_unsearched"},
        {"status": "closed", "halted": "research_belt", "cause": "ue_bands_unsearched"},
        {"status": "halted", "halted": "research_belt", "cause": "knowledge_gap"},
        {
            "status": "halted",
            "halted": "refusal",
            "reason": "stage refused: exit 1: dispatch.ask_stage FAILED in-band: research belt commissions still need answers (game-dev/G1 skin)",
        },
        {
            "status": "halted",
            "halted": "refusal",
            "reason": "stage refused: the research leg left commissions unanswered: ['game-dev/G3']",
        },
    ],
)
def test_unrelated_later_halt_refire_keeps_valid_found_material_cached_as_pre_gate_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, marker: dict
) -> None:
    from coordinator_core.ops.dispatch_emit.pipeline_compose import PRE_GATE_ONLY

    repo = _repo(tmp_path)
    roots = [_plugin(tmp_path, "alpha-plug")]
    run_dir = repo / "state" / "warp" / "run-9"
    run_dir.mkdir(parents=True)
    (run_dir / "research-found-material.json").write_text(
        json.dumps({"findings": [{"cite": "x"}]}),
        encoding="utf-8",
    )
    (run_dir / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    assert emit._found_material_present(repo, "run-9") is True
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: list(roots))
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    belts = emit.resolve_plan_belts(
        (repo / _PLAN_REL).read_text(encoding="utf-8"),
        repo,
        plan_path=_PLAN_REL,
        script_path="state/warp/run-9.workflow.mjs",
    )
    assert belts is not None and belts.pre_mode == PRE_GATE_ONLY
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "false"


def test_pipeline_halted_md_belt_cause_invalidates_found_material_unless_finished(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repo = _repo(tmp_path)
    roots = [_plugin(tmp_path, "alpha-plug")]
    run_dir = repo / "state" / "warp" / "run-9"
    run_dir.mkdir(parents=True)
    (run_dir / "research-found-material.json").write_text(json.dumps({"findings": [{"cite": "x"}]}), encoding="utf-8")
    (run_dir / "halted.md").write_text("ue_bands_unsearched\n", encoding="utf-8")
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "true"
    (run_dir / "finished.md").write_text("done\n", encoding="utf-8")
    assert _pre_spawn(_emit(monkeypatch, repo, roots)) == "false"


def test_the_composed_script_parses(monkeypatch, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = _emit(monkeypatch, _repo(tmp_path), [_plugin(tmp_path, "alpha-plug")])
    path = tmp_path / "run.workflow.mjs"
    path.write_text("async function main() {\n" + script.replace("export const meta", "const meta", 1) + "\n}\n", encoding="utf-8")
    proc = subprocess.run(
        [node, "--check", str(path)], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr


def test_a_script_without_a_belt_script_name_falls_back_to_the_plan_stem(monkeypatch, tmp_path):
    script = _emit(monkeypatch, _repo(tmp_path), [_plugin(tmp_path, "alpha-plug")], script_path=None)
    assert "const _runId = 'p';" in script


def _docs_only(repo: Path) -> None:
    """Rewrites the plan's second row to a docs path so no declared write touches a UE surface."""
    plan = repo / _PLAN_REL
    plan.write_text(plan.read_text(encoding="utf-8").replace("Source/More.cpp", "docs/b.md"), encoding="utf-8")


def test_a_ue_repo_at_m_runs_the_declared_belts_for_a_plan_with_no_ue_write(monkeypatch, tmp_path):
    roots = [_plugin(tmp_path, "alpha-plug", floor="M", triggers=_UE)]
    m_repo = _repo(tmp_path / "m", tshirt="M", write="docs/a.md")
    (m_repo / "Game.uproject").write_text("{}", encoding="utf-8")
    _docs_only(m_repo)
    script = _emit(monkeypatch, m_repo, roots, declared=True)
    assert "alpha-plug:scout" in script and "await _beltLeg('pre-planning'" in script
    assert ", spawn: true }" in script
    belts = emit.resolve_plan_belts(
        (m_repo / _PLAN_REL).read_text(encoding="utf-8"), str(m_repo), plan_path=str(m_repo / _PLAN_REL), roots=roots)
    assert [p["plugin"] for p in belts.pre] and belts.mandatory is True
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    s_repo = _repo(tmp_path / "s", tshirt="S", write="docs/a.md")
    (s_repo / "Game.uproject").write_text("{}", encoding="utf-8")
    _docs_only(s_repo)
    below = emit.resolve_plan_belts(
        (s_repo / _PLAN_REL).read_text(encoding="utf-8"), str(s_repo), plan_path=str(s_repo / _PLAN_REL), roots=roots)
    assert below is None or (not below.pre and below.mandatory is False)


def test_the_cli_plan_route_resolves_the_providers_itself(monkeypatch, tmp_path):
    repo = _repo(tmp_path)
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    monkeypatch.chdir(repo)
    out = repo / "run-7.workflow.mjs"
    assert cli_module.main(["--plan", str(repo / _PLAN_REL), "--out", str(out), "--repo-root", str(repo)]) == cli_module.EXIT_OK
    text = out.read_text(encoding="utf-8")
    assert "await _beltLeg('pre-planning'" in text and "await _beltLeg('end-of-run'" in text
    assert "const _runId = 'run-7';" in text


def test_the_op_lane_size_probe_measures_the_legs(monkeypatch, tmp_path):
    repo = _repo(tmp_path)
    monkeypatch.setattr(research_belts, "declared_ue", lambda _root: False)
    probe = read_spine(repo / _PLAN_REL)[0]
    kw = dict(root=repo, fragment=REVIEW_KW["review_roster_fragment"], schemas=REVIEW_KW["review_stage_schemas"], preamble=None, row_bytes=0)
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [])
    bare = emit_op._plan_probe_bytes(probe, _PLAN_REL, **kw)
    monkeypatch.setattr(research_belts, "installed_plugin_roots", lambda: [_plugin(tmp_path, "alpha-plug")])
    measured = emit_op._plan_probe_bytes(probe, _PLAN_REL, **kw)
    assert bare is not None and measured is not None and measured > bare
