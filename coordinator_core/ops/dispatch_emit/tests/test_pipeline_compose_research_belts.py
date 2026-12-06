"""Research-run composer: the pre-planning and end-of-run research-belt legs wrap the chain, once per run, in every segment shape."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import op as emit_op
from coordinator_core.ops.dispatch_emit import pipeline_compose as pc
from coordinator_core.ops.dispatch_emit import research_belts as rb
from coordinator_core.ops.dispatch_emit.pipeline_compose import (
    ResearchBelts,
    compose_chain_parts,
    compose_chain_script,
    compose_pipeline_script,
    resolve_research_belts,
)
from coordinator_core.ops.dispatch_emit.pipeline_contract import FanOut, Manifest, PipelineInputs, Schedule, Stage
from coordinator_core.ops.dispatch_emit.tests.pipeline_graph import agent_graph

KW = {"run_id": "r1", "agent_type_host": None}
CLOSE = {"op": "research.close", "params": {"scratch_dir": "/repo/state/scratch/y", "run_id": "r1"}}
UE = {"kind": "ue-territory"}
BASIS = "(_beltBasis ? '\\n\\n' + _beltBasis : '') + (_beltFound ? '\\n\\n' + _beltFound : '')"


class _Defs:
    def __init__(self, table: dict) -> None:
        self._table = table

    def get(self, agent_type: str):
        return self._table.get(agent_type)


def _segment(pipeline: str = "alpha", scratch: str = "state/scratch/y"):
    stage = Stage(
        id="w", agent_type="coordinator:b", model="sonnet", template="t.md", schema=None,
        web_caller=False, depends_on=(), fan_out=FanOut("over", None, None, inputs="things"),
        output="{{scratch_dir}}/{{item}}",
    )
    manifest = Manifest(
        pipeline=pipeline, root=Path("m"), flags={}, stages=(stage,), templates={"t.md": "Write under {{scratch_dir}} for {{brief}}. " + "pad " * 50},
        schemas={}, sha256="0" * 64, lists={"things": "list"},
    )
    inputs = PipelineInputs("b", (), scratch, {}, lists={"things": ("a", "b")})
    return manifest, inputs, Schedule(scope={"w": "post"}, levels={"post": (("w",),)})


def _provider(plugin: str, agent: str = "worker", *, missing: bool = False) -> dict:
    return {
        "plugin": plugin, "agent_type": f"{plugin}:{agent}", "model": "sonnet", "min_sizing": "M",
        "research_items_any_size": True, "any_size": False, "missing": missing,
    }


def _belts(**over) -> ResearchBelts:
    base = dict(
        pre=(_provider("alpha"), _provider("zeta")), end=(_provider("alpha", "aligner"),),
        repo_root="/repo", sizing_rel="state/sizings/s.yaml", ask_text="research the grapple hook",
    )
    base.update(over)
    return ResearchBelts(**base)


def _node_accepts(tmp_path: Path, script: str) -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    path = tmp_path / "run.workflow.mjs"
    path.write_text("async function main() {\n" + script.replace("export const meta", "const meta", 1) + "\n}\n", encoding="utf-8")
    proc = subprocess.run(
        [node, "--check", str(path)], capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert proc.returncode == 0, proc.stderr


def test_no_belts_leaves_the_script_byte_identical():
    segments = [_segment()]
    plain = compose_chain_script(segments, next_action=CLOSE, **KW)
    assert compose_chain_script(segments, next_action=CLOSE, belts=None, **KW) == plain
    assert compose_chain_script(segments, next_action=CLOSE, belts=ResearchBelts(), **KW) == plain
    assert "_beltLeg" not in plain


def test_pre_leg_runs_before_the_first_stage_and_every_stage_prompt_carries_the_blocks():
    script = compose_pipeline_script(*_segment(), belts=_belts(), **KW)
    assert script.count("await _beltLeg('pre-planning'") == 1
    assert script.index("await _beltLeg('pre-planning'") < script.index("const pre = {};")
    assert len(agent_graph(script)) >= 1
    assert script.count("+ " + BASIS) == script.count("(RELAY + REVISIONS")
    assert "'pre-planning-research'" in script.split("phases:")[1].split("]")[0]
    assert "'end-of-run-research'" in script.split("phases:")[1].split("]")[0]


def test_pre_leg_halt_returns_the_typed_cause_before_any_stage_or_close():
    script = compose_chain_script([_segment()], next_action=CLOSE, belts=_belts(), **KW)
    halt = "if (_halted) return { ..._halted, results: [], research_belt: _beltReport };"
    assert script.index(halt) < script.index("const pre = {};") < script.index("closeInRun(NEXT_ACTION)")


def test_end_leg_runs_before_the_close_and_a_halt_does_not_close():
    script = compose_chain_script([_segment()], next_action=CLOSE, belts=_belts(), **KW)
    end = script.index("await _beltLeg('end-of-run'")
    halt = script.index("if (_halted) return { ..._halted, results, research_belt: _beltReport };")
    assert script.index("const pre = {};") < end < halt < script.index("await closeInRun(NEXT_ACTION)")
    assert "research_belt: _beltReport" in script.split("await closeInRun(NEXT_ACTION)")[1]


def test_two_providers_both_run_and_a_missing_one_is_carried_to_the_halt():
    belts = _belts(pre=(_provider("alpha"), _provider("zeta", missing=True)))
    script = compose_chain_script([_segment()], next_action=CLOSE, belts=belts, **KW)
    assert "plugin: 'alpha', agent_type: 'alpha:worker'" in script
    assert "plugin: 'zeta', agent_type: 'zeta:worker'" in script
    assert "missing: true" in script


def test_end_only_belts_leave_stage_prompts_untouched():
    script = compose_chain_script([_segment()], next_action=CLOSE, belts=_belts(pre=()), **KW)
    assert "await _beltLeg('pre-planning'" not in script
    assert BASIS not in script
    assert script.count("await _beltLeg('end-of-run'") == 1


def test_chained_segments_run_each_slot_once_and_end_runs_only_while_a_leg_is_delivered():
    segments = [_segment("alpha", "state/scratch/y"), _segment("beta", "state/scratch/y")]
    script = compose_chain_script(segments, next_action=CLOSE, belts=_belts(), **KW)
    assert script.count("await _beltLeg('pre-planning'") == 1
    assert script.count("await _beltLeg('end-of-run'") == 1
    assert "if (new Set(segment_halts.map((h) => h.leg)).size < 2) {" in script
    assert script.index("await _beltLeg('end-of-run'") < script.index("await closeInRun(effective)")
    assert '"state/scratch/y", "state/scratch/y/beta"' in script
    assert "return { ..._halted, results: [], segment_halts: [], research_belt: _beltReport };" in script


def test_split_parts_run_pre_in_the_first_gate_in_the_rest_and_end_in_the_last(monkeypatch):
    segments = [_segment("alpha"), _segment("beta"), _segment("gamma")]
    whole = len(compose_chain_script(segments, belts=_belts(), **KW).encode("utf-8"))
    monkeypatch.setattr(pc, "WORKFLOW_SCRIPT_CAP_BYTES", whole - 1)
    parts = compose_chain_parts(segments, next_action=CLOSE, belts=_belts(), **KW)
    assert len(parts) == 3
    def _pre_flag(script: str) -> str:
        return script.split("await _beltLeg('pre-planning'", 1)[1].split(" });", 1)[0].rsplit("spawn: ", 1)[1]

    spawns = [_pre_flag(p.script) == "true" for p in parts]
    assert [_pre_flag(p.script) == "false" for p in parts] == [False, True, True]
    assert spawns == [True, False, False]
    assert all(p.script.count("await _beltLeg('pre-planning'") == 1 for p in parts)
    assert [p.script.count("await _beltLeg('end-of-run'") for p in parts] == [0, 0, 1]
    assert "'end-of-run-research'" not in parts[0].script.split("phases:")[1].split("]")[0]
    assert "'end-of-run-research'" in parts[2].script.split("phases:")[1].split("]")[0]


def test_split_without_belts_is_unchanged(monkeypatch):
    segments = [_segment("alpha"), _segment("beta")]
    whole = len(compose_chain_script(segments, **KW).encode("utf-8"))
    monkeypatch.setattr(pc, "WORKFLOW_SCRIPT_CAP_BYTES", whole - 1)
    assert compose_chain_parts(segments, belts=ResearchBelts(), **KW) == compose_chain_parts(segments, **KW)


@pytest.mark.parametrize("closing", [True, False])
def test_composed_scripts_parse(tmp_path, closing):
    _node_accepts(tmp_path, compose_chain_script([_segment()], next_action=CLOSE if closing else None, belts=_belts(), **KW))
    _node_accepts(tmp_path, compose_chain_script([_segment(), _segment("beta")], next_action=CLOSE if closing else None, belts=_belts(), **KW))


def _decl(plugin: str, agent: str, floor: str, triggers: list, **over) -> dict:
    doc = {
        "schema": "plugin-pre-planning-stage", "schema_version": 1, "selects": f"{plugin}:{agent}",
        "min_sizing": floor, "write_triggers": triggers,
    }
    doc.update(over)
    return doc


def _plugin(tmp_path: Path, name: str, **files: dict) -> Path:
    root = tmp_path / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    for fname, doc in files.items():
        (root / fname).write_text(json.dumps(doc), encoding="utf-8")
    return root


def _repo(tmp_path: Path, *, declared_ue: bool) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    if declared_ue:
        (repo / "coordinator.local.md").write_text("---\nproject_type: unreal-engine\n---\n", encoding="utf-8")
    return repo


def _resolve(repo: Path, roots: list[Path], tshirt, writes=()):
    return resolve_research_belts(
        repo.as_posix(), sizing_rel="state/sizings/s.yaml", tshirt=tshirt, writes=list(writes), roots=roots,
        defs=_Defs({"zed:probe": {"model": "sonnet"}, "yo:probe": {"model": "sonnet"}}),
    )


def test_declared_repo_runs_a_floor_m_provider_at_xs_and_an_undeclared_repo_skips_it(tmp_path):
    seg = [{"kind": "path-segment", "value": "Source"}]
    plug = _plugin(tmp_path, "zed", **{"pre-planning-stage.json": _decl("zed", "probe", "M", [UE, *seg])})
    declared = _resolve(_repo(tmp_path, declared_ue=True), [plug], "XS")
    assert declared is not None and [p["plugin"] for p in declared.pre] == ["zed"]
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _resolve(plain, [plug], "XS", writes=["Source/a.cpp"]) is None
    assert [p["plugin"] for p in _resolve(plain, [plug], "L", writes=["Source/a.cpp"]).pre] == ["zed"]


def test_unknown_size_passes_only_any_size_or_research_items_any_size(tmp_path):
    seg = [{"kind": "path-segment", "value": "Source"}]
    floor_only = _plugin(tmp_path, "zed", **{"pre-planning-stage.json": _decl("zed", "probe", "M", seg)})
    any_item = _plugin(
        tmp_path, "yo", **{"pre-planning-stage.json": _decl("yo", "probe", "M", seg, research_items_any_size=True)}
    )
    plain = tmp_path / "plain"
    plain.mkdir()
    got = _resolve(plain, [floor_only, any_item], None, writes=["Source/a.cpp"])
    assert got is not None and [p["plugin"] for p in got.pre] == ["yo"]


def test_two_plugins_declaring_the_slot_both_resolve_and_a_missing_agent_stays(tmp_path):
    a = _plugin(tmp_path, "zed", **{"pre-planning-stage.json": _decl("zed", "probe", "XS", [UE])})
    b = _plugin(tmp_path, "yo", **{"pre-planning-stage.json": _decl("yo", "ghost", "XS", [UE])})
    got = _resolve(_repo(tmp_path, declared_ue=True), [a, b], "XS")
    assert [(p["plugin"], p["missing"]) for p in got.pre] == [("yo", True), ("zed", False)]


def test_no_declaration_resolves_to_none(tmp_path):
    bare = _plugin(tmp_path, "bare")
    plain = tmp_path / "plain"
    plain.mkdir()
    assert _resolve(plain, [bare], "XL") is None


def test_op_resolves_through_installed_plugin_roots_and_cites_sizing_paths(tmp_path, monkeypatch):
    plug = _plugin(tmp_path, "zed", **{"end-of-run-research-check.json": _decl(
        "zed", "probe", "XS", [UE], schema="plugin-end-of-run-research-check", aligns_against="research-found-material")})
    monkeypatch.setattr(rb, "installed_plugin_roots", lambda: [plug])
    repo = _repo(tmp_path, declared_ue=True)
    monkeypatch.setattr(
        "coordinator_core.ops.dispatch_emit.agent_route._Definitions", lambda: _Defs({"zed:probe": {"model": "sonnet"}})
    )
    got = emit_op._research_belts_for(repo, sizing_rel="s.yaml", tshirt="S", ask_text="a", writes=["x"])
    assert got is not None and got.pre == () and [p["plugin"] for p in got.end] == ["zed"]
    research = {"targets": [{"source": "repo", "ref": str(repo / "Source" / "a.cpp")}, {"source": "web", "ref": "https://x.y/z"}, {"ref": "docs/a.md"}]}
    assert emit_op._cited_research_paths(repo, research) == ["Source/a.cpp", "docs/a.md"]
    assert emit_op._repo_relative(repo, str(repo / "briefs" / "b.md")) == "briefs/b.md"
