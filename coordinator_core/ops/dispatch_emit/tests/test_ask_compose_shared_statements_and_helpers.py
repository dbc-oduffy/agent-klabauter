"""The composer's shares of whole statements, of small conditions and of the helpers both embedded blitz functions carry."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose as ac
from coordinator_core.ops.dispatch_emit import emit
from coordinator_core.ops.dispatch_emit.compose_size_probe import compose_roadmap_in_run
from coordinator_core.ops.dispatch_emit.tests import test_ask_compose_script_size_budget as sizes
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _production_inputs  # noqa: F401

_MARKER = ac.ASK_MANIFEST_MARKER
_TEMPLATE = "const pathSummary = prompt => `${prompt}\n\n  kept ${1 + 1}`\n"


def _blitz(name: str, indent: str = "", extra: str = "") -> str:
    batch = f"const batchItems = (items, {{maxPerAgent = 10}} = {{}}) => {{\n{indent}const n = maxPerAgent\n{indent}return items.slice(0, n)\n}}\n"
    return (f"const {name} = (() => {{\nasync function {name}(args) {{\n{batch}{_TEMPLATE}{extra}"
            f"return pathSummary(String(batchItems(args)))\n}}\nreturn {name};\n}})();\n")


def _script(*parts: str) -> str:
    return f"// top\n{_MARKER}\n" + "".join(parts)


def _node(script: str) -> str:
    done = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_equal_helpers_move_ahead_of_both_functions_and_the_answers_stay():
    ends = "console.log(await roadmapBlitz([1, 2]), await planBlitz([3]))\n"
    before = _script(_blitz("roadmapBlitz"), _blitz("planBlitz", "  "), ends)
    after = ac._share_blitz_helpers(before)
    assert after.count("const batchItems = ") == 1 and after.count("const pathSummary = ") == 1
    assert after.index("const batchItems = ") < after.index(_MARKER) < after.index("roadmapBlitz(args)")
    assert "\n\n  kept " in after, "text inside a template keeps its spaces"
    assert _node(after) == _node(before)


def test_a_helper_that_differs_or_is_declared_a_third_time_stays():
    other = _blitz("planBlitz").replace("slice(0, n)", "slice(1, n)")
    after = ac._share_blitz_helpers(_script(_blitz("roadmapBlitz"), other))
    assert after.count("const batchItems = ") == 2 and after.count("const pathSummary = ") == 1
    third = _script(_blitz("roadmapBlitz"), _blitz("planBlitz"), "let batchItems = 1\n")
    assert ac._share_blitz_helpers(third).count("const batchItems = ") == 2
    one = _script(_blitz("planBlitz"))
    assert ac._share_blitz_helpers(one) == one


def test_a_statement_written_twice_becomes_one_arrow_and_once_stays():
    twice = _script(ac._SPLIT_STAGE_JS, "\n", ac._SPLIT_STAGE_JS, "\n", ac._TEST_RUNNER_UNDECLARED_JS)
    after = ac._share_statements(twice)
    assert after.count("_splitHalt();") == 2 and after.count("const _splitHalt = ") == 1
    assert "_undeclaredRunnerHalt" not in after


def test_the_shared_conditions_answer_as_the_inline_ones():
    use = f"const rows = [{{}}, {{owed_by: 'em'}}, {{owed_by: []}}].map((i) => {ac._HAS_OWED_BY_JS});\n"
    ids = f"const ids = {ac._LEG_INFRA_FAULT_IDS_JS}({{leg_infra_fault: ['a', {{node_id: 'b'}}, 3]}});\n"
    show = "console.log(JSON.stringify([rows, ids]));\n"
    before = _script("{", use, ids, show, "}\n", "{", use, ids, show, "}\n")
    after = ac._share_pure_exprs(before, ac._PACKED_EXPRS)
    assert after.count("_owedToOther(i)") == 2 and after.count("_infraFaultIds(") == 2
    assert _node(after) == _node(before)


_ARROWS = [e[0] for e in (*ac._PACKED_EXPRS, *ac._EARLY_PACKED_EXPRS)] + ["_undeclaredRunnerHalt", "_splitHalt", "_adoptResumePlan", "_askGate"]


def _scopes(jobs: list, tmp_path: Path) -> list:
    """trap: one native node start for every job; the node host cannot pass `--expose-internals`."""
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps(jobs), encoding="utf-8")
    checker = Path(__file__).parent / "fixtures" / "scope_check.cjs"
    done = subprocess.run(["node", "--expose-internals", str(checker), str(path)], capture_output=True, text=True, timeout=60)
    if done.returncode == 3:
        pytest.skip("this node carries no parser")
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_every_shared_arrow_reads_the_names_its_uses_would_read(tmp_path, monkeypatch, _production_inputs):  # noqa: F811
    monkeypatch.setattr(ac._script_rename, "shorten_identifiers", lambda script, *_: script)
    monkeypatch.setattr(ac, "_STAGE_MEMO", {})
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", 10**9)
    relayed = sizes._compose(sizes._PIN_ROOT, "bare_relayed", staged_out={}, **sizes._STUB_BLITZ, **sizes._STUB_ROADMAP)
    roadmap = compose_roadmap_in_run(str(Path(__file__).resolve().parents[4]), staged_out={})
    probe = "const _a = () => _inner;\nconst _b = (_inner) => _inner;\n{ const _inner = 1; _a(); _a(); _b(_inner); _b(_inner); }\n"
    jobs = [[relayed, _ARROWS], [roadmap, [*_ARROWS, "fillBaton"]], [probe, ["_a", "_b"]]]
    in_relayed, in_roadmap, in_probe = _scopes(jobs, tmp_path)
    assert in_probe["_a"]["bad"] and not in_probe["_b"]["bad"], "the check must see a name only a block declares"
    for found, absent in ((in_relayed, {"_splitHalt"}), (in_roadmap, set())):
        assert {n: f["bad"] for n, f in found.items() if f["bad"]} == {}
        assert {n for n, f in found.items() if f["declarations"] != 1 or f["uses"] < 2} == absent
