"""split() emits a thin parent and sha-named children; the shared driver runs them under node."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import textwrap

import pytest

from coordinator_core.ops.dispatch_emit import ask_phase_children as apc
from coordinator_core.ops.dispatch_emit.ask_phase_children import PhaseGroup, split

RECORD = "state/warp/run-1"
PRELUDE = "export const meta = { name: 'ask', description: 'd' };\n"
STAGE_BODY = "const BIG_STAGE_BODY_MARKER = 1;\nconst total = n + 1;"
GROUPS = [
    PhaseGroup("plan", "const plan_ref = 'p-' + run_id;", ("run_id",), ("plan_ref",)),
    PhaseGroup("review", STAGE_BODY.replace("n + 1", "plan_ref.length"), ("plan_ref",), ("total",)),
]
SEED = {"run_id": "r1", "repo_root": "/repo"}


def test_parent_has_no_stage_body_and_manifest_matches_children():
    parent, children = split(PRELUDE, GROUPS, RECORD, SEED)
    assert "BIG_STAGE_BODY_MARKER" not in parent
    assert parent.startswith(PRELUDE.rstrip("\n"))
    assert apc.driver_js() in parent
    assert len(children) == len(GROUPS)
    manifest = json.loads(re.search(r"const _PHASE_MANIFEST = (.*);\n", parent).group(1))
    assert [c["rel"] for c in manifest["children"]] == list(children)
    assert manifest["prelude_args"] == SEED
    assert manifest["children"][1]["carried_in"] == ["plan_ref"]
    assert any("BIG_STAGE_BODY_MARKER" in text for text in children.values())


def test_child_paths_are_sha_suffixed_posix_under_record_dir():
    _, children = split(PRELUDE, GROUPS, RECORD, SEED)
    for rel, text in children.items():
        assert rel.startswith(f"{RECORD}/phases/")
        assert "\\" not in rel and not re.match(r"[A-Za-z]:", rel) and not rel.startswith("/")
        sha = re.search(r"\.phase-([0-9a-f]{64})\.workflow\.mjs$", rel).group(1)
        assert hashlib.sha256(text.encode()).hexdigest() == sha


def test_child_edit_changes_only_that_childs_path():
    parent_a, a = split(PRELUDE, GROUPS, RECORD, SEED)
    edited = [GROUPS[0], PhaseGroup("review", GROUPS[1].body_js + "\nconst extra = 1;", ("plan_ref",), ("total",))]
    parent_b, b = split(PRELUDE, edited, RECORD, SEED)
    assert set(a) & set(b) == {next(iter(a))}
    assert parent_a != parent_b


@pytest.mark.parametrize("bad", ["", "/abs/dir", "C:/dir", "a\\b", "a/../b", "a//b", "./a"])
def test_record_dir_refused_when_not_repo_relative_posix(bad):
    with pytest.raises(ValueError):
        split(PRELUDE, GROUPS, bad, SEED)


def test_refuses_bad_groups():
    with pytest.raises(ValueError, match="kebab"):
        split(PRELUDE, [PhaseGroup("Bad Name", "")], RECORD)
    with pytest.raises(ValueError, match="duplicate"):
        split(PRELUDE, [PhaseGroup("a", ""), PhaseGroup("a", "")], RECORD)
    with pytest.raises(ValueError, match="identifier"):
        split(PRELUDE, [PhaseGroup("a", "", ("x-y",))], RECORD)
    with pytest.raises(ValueError, match="supplies"):
        split(PRELUDE, [PhaseGroup("a", "", ("ghost",))], RECORD, SEED)
    split(PRELUDE, GROUPS, RECORD, SEED)
    with pytest.raises(ValueError, match="supplies"):
        split(PRELUDE, GROUPS[::-1], RECORD, SEED)


def test_child_returns_json_of_carried_out_only():
    child = apc.child_js(GROUPS[0])
    assert "let { run_id } = _phaseTake(args);" in child
    assert child.rstrip().endswith("return JSON.stringify(await _phaseCross({ plan_ref }));")


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_driver_runs_children_in_order_and_refuses_bad_returns(tmp_path):
    parent, children = split(PRELUDE, GROUPS, RECORD, SEED)
    harness = textwrap.dedent(
        """
        const fs = require('fs');
        const [parent, childrenJson, mode] = process.argv.slice(2);
        const children = JSON.parse(childrenJson);
        const calls = [];
        const workflow = async ({ scriptPath }, args) => {
          const rel = scriptPath.replace('/repo/', '');
          calls.push({ rel, args });
          if (mode === 'bad') return 'not json';
          const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
          const body = children[rel].replace(/^export const meta.*\\n/, '');
          return await new AsyncFunction('args', body)(args);
        };
        const body = parent.replace(/^export const meta.*\\n/, '');
        const run = new (Object.getPrototypeOf(async function () {}).constructor)('workflow', 'args', body);
        run(workflow, {}).then(
          (r) => console.log(JSON.stringify({ r: JSON.parse(r), calls })),
          (e) => console.log(JSON.stringify({ error: String(e.message), calls })),
        );
        """
    )
    script = tmp_path / "h.js"
    script.write_text(harness)

    def run(mode):
        out = subprocess.run(
            ["node", str(script), parent, json.dumps(children), mode], capture_output=True, text=True, check=True
        )
        return json.loads(out.stdout)

    ok = run("ok")
    assert [c["args"] for c in ok["calls"]] == [{"run_id": "r1"}, {"plan_ref": "p-r1"}]
    assert ok["r"]["total"] == len("p-r1") and ok["r"]["plan_ref"] == "p-r1"
    bad = run("bad")
    assert "non-JSON" in bad["error"] and len(bad["calls"]) == 1


def test_a_child_over_the_ceiling_is_refused():
    big = PhaseGroup("big", "const x = '" + "a" * apc.ASK_CHILD_CEILING_BYTES + "';")
    with pytest.raises(ValueError, match="exceeds"):
        split(PRELUDE, [big], RECORD)


def test_a_body_redeclaring_a_carried_in_name_is_refused():
    bad = PhaseGroup("g", "const run_id = 1;\nconst out = 2;", ("run_id",), ("out",))
    with pytest.raises(ValueError, match="redeclares"):
        split(PRELUDE, [bad], RECORD, SEED)


def test_a_body_missing_a_carried_out_declaration_is_refused():
    bad = PhaseGroup("g", "const other = 1;", ("run_id",), ("out",))
    with pytest.raises(ValueError, match="does not declare"):
        split(PRELUDE, [bad], RECORD, SEED)
