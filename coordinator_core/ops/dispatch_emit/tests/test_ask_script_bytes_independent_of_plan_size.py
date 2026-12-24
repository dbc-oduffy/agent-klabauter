"""The composed workflow script's byte size does not grow with the plan's size, at the real runner cap.

Two entries compose a script over a plan: `ask_compose.compose_ask_script` (the engine-ask, which reads rows at run
time) and `emit.emit_script` (the plan route, whose row bodies are read at run time and whose repeated instructions
are named once when the script would pass the cap).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, ask_roadmap, emit
from coordinator_core.ops.dispatch_emit.tests._size_l_plan import SIZING_REL, build_size_l_plan, isolate_launch_dirs
from coordinator_core.ops.dispatch_emit.tests.conftest import REVIEW_KW
from coordinator_core.warm.caller_context import resolve_caller_context

_SMALL = {"rows": 14, "plan_bytes": 74_000}
_LARGE = {"rows": 33, "plan_bytes": 228_000}
_DELTA_BUDGET = 4096
_PLUGIN_ROOT = resolve_caller_context().plugin_root


def _ask_script(root: Path, plan_rel: str, run_id: str) -> str:
    return ask_compose.compose_ask_script(
        repo_root=str(root),
        prompt=None,
        sizing_rel=SIZING_REL,
        run_id=run_id,
        session_id=None,
        script_path="x.mjs",
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(_PLUGIN_ROOT),
    )


def _plan_route_script(root: Path, plan_rel: str, run_id: str) -> str:
    return emit.emit_script(root / plan_rel, repo_root=root, **REVIEW_KW)


def _script_bytes(compose, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, **plan) -> int:
    isolate_launch_dirs(monkeypatch, tmp_path)
    root = tmp_path / name
    root.mkdir()
    repo_root, plan_rel, run_id = build_size_l_plan(root, **plan)
    return len(compose(repo_root, plan_rel, run_id).encode("utf-8"))


def _assert_independent(compose, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    small = _script_bytes(compose, tmp_path, monkeypatch, "small", **_SMALL)
    large = _script_bytes(compose, tmp_path, monkeypatch, "large", **_LARGE)
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert cap == 524288
    assert small < cap and large < cap, f"74 KB plan script {small} bytes, 228 KB plan script {large} bytes (cap {cap})"
    assert abs(large - small) < _DELTA_BUDGET, (
        f"script is {small} bytes over the 74 KB/14-row plan and {large} over the 228 KB/33-row plan: "
        f"delta {large - small} (budget {_DELTA_BUDGET})"
    )


@pytest.fixture
def _production_inputs(monkeypatch):
    """Hoisting on and the installed plugin's roster: the suite-wide fixtures strip both, and a real emit has them."""
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)


@pytest.mark.skipif(not _PLUGIN_ROOT, reason="plugin root does not resolve; plan-blitz and roadmap-blitz are unreachable")
def test_engine_ask_script_bytes_do_not_grow_with_the_plan(tmp_path, monkeypatch, _production_inputs):
    _assert_independent(_ask_script, tmp_path, monkeypatch)


def test_plan_route_script_bytes_do_not_grow_with_the_plan_bytes(tmp_path, monkeypatch, _production_inputs):
    """Same row count, plan bytes 74 KB then 228 KB: the plan route's per-row prompt text stays row-count-proportional, so only the plan's bytes are varied."""
    rows = _LARGE["rows"]
    small = _script_bytes(_plan_route_script, tmp_path, monkeypatch, "small", rows=rows, plan_bytes=_SMALL["plan_bytes"])
    large = _script_bytes(_plan_route_script, tmp_path, monkeypatch, "large", rows=rows, plan_bytes=_LARGE["plan_bytes"])
    cap = emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert cap == 524288
    assert small < cap and large < cap, f"plan route scripts {small} / {large} bytes (cap {cap})"
    assert abs(large - small) < _DELTA_BUDGET, f"plan route script {small} bytes at 74 KB, {large} at 228 KB (budget {_DELTA_BUDGET})"


def test_the_228kb_33_row_plan_route_script_is_under_the_cap(tmp_path, monkeypatch, _production_inputs):
    large = _script_bytes(_plan_route_script, tmp_path, monkeypatch, "large", **_LARGE)
    assert large < emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_an_over_cap_plan_script_shares_its_text_without_changing_any_prompt(tmp_path, monkeypatch, _production_inputs):
    """Undoing the sharing gives back the script composed with no cap; the agent types stay readable in the text."""
    from coordinator_core.ops.dispatch_emit import prompt_fragments

    isolate_launch_dirs(monkeypatch, tmp_path)
    repo_root, plan_rel, run_id = build_size_l_plan(tmp_path, **_LARGE)
    cap = 300_000
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", cap)
    shared = _plan_route_script(repo_root, plan_rel, run_id)
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    whole = _plan_route_script(repo_root, plan_rel, run_id)

    assert len(whole.encode("utf-8")) > cap > len(shared.encode("utf-8"))
    undone = prompt_fragments.resolve_fragment_refs(shared).replace(emit._SHARED_TEXT_MARKER + "\n", "")
    assert undone == prompt_fragments.resolve_fragment_refs(whole)
    types = [name for _, _, name in emit._code_agent_type_options(whole)]
    assert types and [name for _, _, name in emit._code_agent_type_options(shared)] == types
    assert shared.split(emit._SHARED_TEXT_MARKER)[0] == whole[: shared.index(emit._SHARED_TEXT_MARKER)]
    # external-constraint: the native Workflow host refuses eval and new Function, and a nested workflow() returns no functions.
    # Any function outside string text would be left over here as a non-literal operand.
    decls = re.findall(r"^const _PFC?\d+ = .*$", shared, re.M)
    literal = r"'(?:\\.|[^'\\])*'"
    data = re.compile(rf"const _PFC?\d+ = (?:(?:{literal}|_PFC?\d+)(?: \+ (?:{literal}|_PFC?\d+))*|(?P<json>[\[{{].*));")
    assert decls
    for line in decls:
        m = data.fullmatch(line)
        assert m, line[:200]
        if m["json"]:
            json.loads(re.sub(r"\b_PFC?\d+\b", "null", m["json"]))
    for token in ("eval(", "new Function", "workflow("):
        assert shared.count(token) == whole.count(token)


_NODE_HARNESS = """const _fs = require('fs');
const _eval = (p) => { const src = _fs.readFileSync(p, 'utf8'); return new Function(src.slice(src.indexOf('\\n') + 1))(); };
const _nested = async () => { throw new Error('workflow() cannot be called from within a child workflow \\u2014 nesting is limited to one level'); };
const _plain = async (o) => _eval(o.scriptPath);
const _run = async (args, workflow, calls) => {
  const _repoRoot = __ROOT__;
  __BLOCK__
  return { body: _rowBody(__ID__) };
};
"""


def _plan_reference(root: Path, bodies: dict[str, str]) -> dict:
    from coordinator_core.ops.dispatch_emit.wave_map import WaveRow

    plan_rel = "docs/plans/p.md"
    plan = root / plan_rel
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text("# plan\n" + "".join(f"- id: {rid}\n  body: |\n    {text}\n" for rid, text in bodies.items()), encoding="utf-8")
    rows = [WaveRow(id=rid, title=rid, surface="m", writes=[], reads=[], depends_on=[], body=text) for rid, text in bodies.items()]
    ref = emit._plan_reference(root, plan_rel, rows)
    assert ref is not None and ref["parts"]
    return ref


def _node(root: Path, ref: dict, tail: str) -> dict:
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("node unavailable")
    harness = (
        _NODE_HARNESS.replace("__ROOT__", json.dumps(root.as_posix()))
        .replace("__BLOCK__", ask_compose.row_body_reader_js(ref))
        .replace("__ID__", json.dumps("C1"))
    )
    prog = "(async () => {\n" + harness + tail + "})();\n"
    out = subprocess.run(
        [node, "-"], input=prog, capture_output=True, text=True, timeout=60, check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(out.stdout)


_TAIL_NESTED = """
const calls = [];
const r = await _run(undefined, async (o) => { calls.push(o.scriptPath); return _nested(); }, calls);
console.log(JSON.stringify({ r, calls }));
"""

_TAIL_WITH_TEXTS = """
const given = {};
for (const p of __PARTS__) given[p.sha256] = _eval(__ROOT__ + '/' + p.path);
const calls = [];
const r = await _run({ __ARG__: given }, async (o) => { calls.push(o.scriptPath); return _plain(o); }, calls);
console.log(JSON.stringify({ r, calls }));
"""


def test_a_row_reader_in_a_nested_child_defers_its_reads_instead_of_calling_workflow_twice(tmp_path):
    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGE_PENDING_KEY

    ref = _plan_reference(tmp_path, {"C1": "Change `alpha` only. " * 30})
    got = _node(tmp_path, ref, _TAIL_NESTED)
    pending = got["r"][STAGE_PENDING_KEY]
    assert pending["read_deferred"] is True
    assert [p["sha256"] for p in pending["reads"]] == [p["sha256"] for p in ref["parts"]]
    assert len(got["calls"]) == 1


def test_a_row_reader_given_its_part_texts_in_args_reads_the_body_and_calls_no_workflow(tmp_path):
    import json

    from coordinator_core.ops.dispatch_emit.nested_run_contract import STAGED_PART_TEXTS_ARG

    text = "Change `alpha` only. " * 30
    ref = _plan_reference(tmp_path, {"C1": text})
    tail = (
        _TAIL_WITH_TEXTS.replace("__PARTS__", json.dumps(ref["parts"]))
        .replace("__ROOT__", json.dumps(tmp_path.as_posix()))
        .replace("__ARG__", STAGED_PART_TEXTS_ARG)
    )
    got = _node(tmp_path, ref, tail)
    assert got["r"] == {"body": text.rstrip("\n")}
    assert got["calls"] == []


def test_plan_route_script_carries_a_reference_and_row_body_splice_not_the_body(tmp_path, monkeypatch):
    isolate_launch_dirs(monkeypatch, tmp_path)
    repo_root, plan_rel, run_id = build_size_l_plan(tmp_path, **_LARGE)
    script = _plan_route_script(repo_root, plan_rel, run_id)
    assert f"{emit._ROW_BODY_FN}(" in script
    assert f"of `{plan_rel}` (plan sha256 " in script
    assert "its first line: " in script
    assert "Read the named module before editing it. The change keeps every capability the incumbent has, " * 3 not in script


def test_the_launcher_script_reads_only_starts_and_part_or_row_readers(tmp_path):
    from coordinator_core.ops.dispatch_emit import fan_launcher
    from coordinator_core.ops.dispatch_emit.tests._child_script_reads import assert_only_part_and_row_reads

    child = fan_launcher.LaunchChild(run_id="r1", sizing_rel=SIZING_REL, emit_params={})
    reads = assert_only_part_and_row_reads(fan_launcher._render(tmp_path, "parent", [child], []))
    assert len(reads) == 1 and reads[0].endswith("+'/'+ph.path"), reads
