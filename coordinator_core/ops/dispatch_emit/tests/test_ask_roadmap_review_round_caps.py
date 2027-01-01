"""The roadmap arm's per-baton review-round cap: the composed wave block, run under node."""
import json
import shutil
import subprocess

import pytest

from coordinator_core.ops.dispatch_emit.ask_roadmap import roadmap_round_state, roadmap_stage_lines
from coordinator_core.roadmap import gate_v2
from coordinator_core.win_portability import no_console_creationflags

SIZING = "state/sizings/2026-12/2026-12-22-rm-caps.yaml"
PRIOR = "ask-20261222T120000-aaaaaa"
RUN = "ask-20261222T130000-bbbbbb"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _plan(baton):
    return f"docs/plans/2026-12/2026-12-22-{baton}.md"


@pytest.fixture
def root(tmp_path, monkeypatch):
    rows = []
    for baton, size in (("old-l", "L"), ("old-xl", "XL"), ("new-l", "L"), ("old-m", "M")):
        sizing = f"state/sizings/2026-12/2026-12-22-{baton}.yaml"
        _write(tmp_path / sizing, f"estimate:\n  tshirt: {size}\n")
        _write(tmp_path / _plan(baton), f"---\nsizing_object: \"{sizing}\"\n---\n")
        rows.append({"id": baton, "plan": {"path": _plan(baton)}, "sizing_objects": []})
    monkeypatch.setattr(gate_v2, "compute_gate_report", lambda *a, **k: {"batons": rows})
    _write(tmp_path / SIZING, "estimate:\n  tshirt: XL\n")
    return tmp_path


def _review(root, baton, run=PRIOR, trail="blitz"):
    pointer = root / "scratch/warp" / run / trail / "wave-0-x" / f"{baton}.review-coordinator-staff-eng-pointer.md"
    _write(pointer, json.dumps({"verdict": "APPROVED"}))
    _write(root / "state/warp" / run / "run.json", json.dumps({"sizing_rel": SIZING}))
    return pointer.relative_to(root).as_posix()


def test_only_batons_at_their_size_cap_are_capped_and_the_trail_is_numbered(root):
    finding = _review(root, "old-l")
    _review(root, "old-xl")
    _review(root, "old-m")
    capped, trail = roadmap_round_state(root, SIZING, RUN)
    assert capped == {"old-l": {"plan": _plan("old-l"), "findings": [finding]}}
    assert trail == "blitz-r2"
    _review(root, "old-xl", trail="blitz-r2")
    assert set(roadmap_round_state(root, SIZING, RUN)[0]) == {"old-l", "old-xl"}


def test_a_refired_run_id_never_reuses_its_own_trail(root):
    _review(root, "old-l", run=RUN, trail="blitz-r2")
    assert roadmap_round_state(root, SIZING, RUN)[1] == "blitz-r3"


def test_a_capped_baton_with_no_plan_file_is_reviewed_again(root):
    _review(root, "old-l")
    (root / _plan("old-l")).unlink()
    assert roadmap_round_state(root, SIZING, RUN)[0] == {}


def test_a_first_fire_caps_nothing_and_keeps_the_first_trail(root):
    assert roadmap_round_state(root, SIZING, RUN) == ({}, "blitz")


def _run_waves(root, batons, verdict="ready"):
    node = shutil.which("node")
    if not node:
        pytest.skip("node not on PATH")
    capped, trail = roadmap_round_state(root, SIZING, RUN)
    lines = roadmap_stage_lines(
        repo_root=root.as_posix(), run_id=RUN, interaction_mode="pm", plan_blitz_args={"x": 1},
        capped=capped, trail=trail,
    )
    body = "\n".join(lines)
    wave = [{"id": b, "planPath": _plan(b)} for b in batons]
    program = (
        f"const REPO_ROOT = '/r', _sizingRel = 's', _runId = {json.dumps(RUN)}; "
        "let _halted = null, _rb = null, _nextAction = null;\n"
        "const _ready = [], _unfired = [], _pulled = [], _errored = [], _blitzed = [], _trails = [], _legs = [];\n"
        "const phase = () => {}; const log = () => {};\n"
        f"const roadmapBlitz = async () => ({{ gate_report_path: 'g', stage: {{ waves: [{{ index: 0, batons: {json.dumps(wave)} }}] }} }});\n"
        "const planBlitz = async (a) => { _blitzed.push(a.batons.map((b) => b.id)); _trails.push(a.trailDir); "
        "return { ready: a.batons.map((b) => ({ batonId: b.id, planPath: b.planPath })) }; };\n"
        "const agent = async (p, o) => { if (o.label !== 'plan-apply-last-round') return { converged: true }; "
        f"_legs.push(String(p)); return {{ verdict: {json.dumps(verdict)}, defects: ['missing field'] }}; }};\n"
        "(async () => {\n" + body + "\n"
        "process.stdout.write(JSON.stringify({ blitzed: _blitzed, trails: _trails, legs: _legs, ready: _ready, "
        "pulled: _pulled, unfired: _unfired, errored: _errored, halted: _halted }));\n})();\n"
    )
    done = subprocess.run(
        [node, "-"], input=program, capture_output=True, text=True, timeout=30, **no_console_creationflags(),
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_an_exhausted_baton_is_applied_while_a_fresh_one_in_its_wave_is_reviewed(root):
    finding = _review(root, "old-l")
    got = _run_waves(root, ["old-l", "new-l"])
    assert got["blitzed"] == [["new-l"]]
    assert got["trails"] == [f"scratch/warp/{RUN}/blitz-r2/wave-0"]
    assert len(got["legs"]) == 1 and finding in got["legs"][0] and _plan("old-l") in got["legs"][0]
    assert sorted(r["planPath"] for r in got["ready"]) == [_plan("new-l"), _plan("old-l")]
    assert got["pulled"] == [] and got["unfired"] == [] and got["halted"] is None


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_an_all_exhausted_wave_calls_no_plan_blitz_and_a_not_ready_plan_is_pulled(root):
    _review(root, "old-l")
    got = _run_waves(root, ["old-l"], verdict="blocked")
    assert got["blitzed"] == [] and got["ready"] == []
    assert [p["planPath"] for p in got["pulled"]] == [_plan("old-l")]
    assert [u["reason"] for u in got["unfired"]] == ["pulled"]
    assert "missing field" in got["halted"]["reason"]


@pytest.mark.cadence
@pytest.mark.spawns_process
def test_a_first_fire_reviews_every_baton_and_spawns_no_apply_leg(root):
    got = _run_waves(root, ["old-l", "new-l"])
    assert got["blitzed"] == [["old-l", "new-l"]] and got["legs"] == []
    assert got["trails"] == [f"scratch/warp/{RUN}/blitz/wave-0"]
