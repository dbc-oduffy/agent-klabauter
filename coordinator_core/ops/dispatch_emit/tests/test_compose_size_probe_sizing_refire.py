"""The sizing-refire and resume probe arms compose with the kwargs a real mint passes, and a staged mint stays under the cap."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, compose_size_probe, detached_emit, emit, emit_failure, prompt_fragments, resume_snapshot
from coordinator_core.ops.dispatch_emit.tests.test_ask_compose_script_size_budget import _SIZING_REL, _write_sizing
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT

_ENGINE_ROOT = Path(ask_compose.__file__).resolve().parents[3]
_WITNESS_SIZING = "state/sizings/2026-12/2026-12-03-0ef6b4-4-resume-script-over-cap.yaml"
_SLACK = 4096
_PLAN = "docs/plans/2026-12/nine-row.md"
_NINE_ROWS = [f"C{i}" for i in range(1, 10)]

pytestmark = pytest.mark.skipif(not _PLUGIN_ROOT, reason="plugin root did not resolve; plan-blitz.mjs is unreachable")


@pytest.fixture
def _production_inputs(monkeypatch):
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT)


@pytest.fixture
def _witness_root(tmp_path):
    target = tmp_path / _WITNESS_SIZING
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes((_ENGINE_ROOT / _WITNESS_SIZING).read_bytes())
    return tmp_path


@pytest.fixture
def _spied_compose(monkeypatch):
    seen: list[dict] = []
    real = ask_compose.compose_ask_script

    def spy(**kw):
        seen.append({k: kw.get(k) for k in ("plan_blitz_args", "staged_out", "resume_script", "prior_run_ids")})
        return real(**kw)

    monkeypatch.setattr(ask_compose, "compose_ask_script", spy)
    return seen


def test_refire_probe_passes_the_plan_blitz_args_the_mint_resolves_for_an_m_plus_sizing(tmp_path, _production_inputs, _spied_compose):
    _write_sizing(tmp_path)
    out = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL)
    passed = [c["plan_blitz_args"] for c in _spied_compose if c["plan_blitz_args"]]
    assert passed and passed[0].get("provisionSidecarCli")
    assert "plan_blitz_args" not in out["defaulted_kwargs"]
    assert all(c["staged_out"] is not None for c in _spied_compose)


def test_resumed_refire_probe_keeps_the_plan_blitz_args_beside_the_predecessor_state(tmp_path, _production_inputs, _spied_compose):
    """A `resumed_from` probe carries the predecessor's run ids and still passes the mint's `plan_blitz_args`."""
    _write_sizing(tmp_path)
    out = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL, resumed_from="warp-x-aaaaaa-20261209T000000-bbbbbb")
    resumed = [c for c in _spied_compose if c["prior_run_ids"]]
    assert resumed and all(c["plan_blitz_args"] and c["staged_out"] is not None for c in resumed)
    assert "plan_blitz_args" not in out["defaulted_kwargs"]


def test_refire_probe_passes_no_plan_blitz_args_for_a_sizing_with_no_planning_arm(tmp_path, _production_inputs, _spied_compose):
    import yaml

    path = tmp_path / _SIZING_REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"estimate": {"tshirt": "S"}, "route": "dispatch", "status": "sized", "intent": "x"}), encoding="utf-8")
    out = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL)
    assert all(not c["plan_blitz_args"] for c in _spied_compose)
    assert "plan_blitz_args" in out["defaulted_kwargs"]


@pytest.mark.skipif(not (_ENGINE_ROOT / _WITNESS_SIZING).is_file(), reason="witness sizing is not in this tree")
def test_witness_sizing_refire_stays_under_the_cap_minus_slack(_witness_root, _production_inputs):
    out = compose_size_probe.measure_sizing_refire(str(_witness_root), _WITNESS_SIZING)
    assert out["refused"] is False
    assert out["total_bytes"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP - _SLACK, out
    assert out["staged_count"] > 0


@pytest.mark.skipif(not (_ENGINE_ROOT / _WITNESS_SIZING).is_file(), reason="witness sizing is not in this tree")
def test_witness_sizing_composed_without_a_sink_is_refused_over_the_cap(_witness_root, _production_inputs, monkeypatch):
    """The control that pins staging as what keeps the mint under the cap: the same compose with no sink refuses at a cap the staged mint meets."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs

    staged = compose_size_probe.measure_sizing_refire(str(_witness_root), _WITNESS_SIZING)
    assert staged["refused"] is False
    monkeypatch.setattr(emit, "_WORKFLOW_SCRIPT_BYTE_CAP", staged["total_bytes"] + _SLACK)
    fragment, schemas = _load_review_inputs("plan")
    token = emit._HEADLESS_RUNNER.set(False)
    try:
        with pytest.raises(ask_compose.AskComposeRefused, match=r"-byte cap"):
            ask_compose.compose_ask_script(
                repo_root=str(_witness_root), prompt=None, sizing_rel=_WITNESS_SIZING, run_id="probe-unstaged-control",
                session_id=None, in_run_commit=True, review_roster_fragment=fragment, review_stage_schemas=schemas,
                plan_blitz_args=compose_size_probe._mint_plan_blitz_args(str(_witness_root), _WITNESS_SIZING),
            )
    finally:
        emit._HEADLESS_RUNNER.reset(token)


def test_resume_mint_arm_of_a_nine_row_m_plus_plan_is_under_the_cap_minus_slack(tmp_path, _production_inputs, _spied_compose):
    _write_sizing(tmp_path)
    run_id = "warp-x-aaaaaa-20261209T000000-bbbbbb"
    plan = tmp_path / _PLAN
    plan.parent.mkdir(parents=True, exist_ok=True)
    plan.write_text("\n".join(f"- id: {r}" for r in _NINE_ROWS), encoding="utf-8")
    assert resume_snapshot.write(tmp_path, run_id, _PLAN, [], _NINE_ROWS) is not None
    out = compose_size_probe.measure_resume_mint(str(tmp_path), _SIZING_REL, run_id, _PLAN)
    assert out["resume_rows"] == _NINE_ROWS
    assert out["refused"] is False
    assert out["total_bytes"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP - _SLACK, out
    assert out["headroom"] >= _SLACK
    assert any(c["resume_script"] and c["plan_blitz_args"] and c["staged_out"] is not None for c in _spied_compose)


def test_deferred_emit_of_a_raw_ask_returns_a_staged_script_under_the_cap(tmp_path, _production_inputs):
    """`detached_emit.run` over the production emit (no stub): the minted run's script is written, staged and within the cap."""
    from coordinator_core.hooks.submit_engine_ask import _default_emit
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir
    from coordinator_core.ops.dispatch_emit.nested_run_contract import RUN_SCRIPT_SUFFIX

    (tmp_path / ".git").mkdir()
    run_id = "ask-20261209T000000-abcdef"
    params = tmp_path / "params.json"
    params.write_text(json.dumps({"ask": "Fix: a short engine-ask.", "target_root": str(tmp_path)}), encoding="utf-8")
    gone = subprocess.Popen([sys.executable, "-c", "pass"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    gone.wait()
    code = detached_emit.run(tmp_path, run_id, gone.pid, params, emit=_default_emit, wait_cap_s=2.0, poll_s=0.01)
    script = tmp_path / RUN_DIR_ROOT / f"{run_id}{RUN_SCRIPT_SUFFIX}"
    assert code == 0, emit_failure.read(tmp_path, run_id)
    assert script.is_file() and script.stat().st_size <= emit._WORKFLOW_SCRIPT_BYTE_CAP
    assert any((record_dir(tmp_path, run_id) / "prompts").glob("*.md"))


def test_refire_mint_of_a_small_m_plus_plan_is_staged_and_under_the_cap_minus_slack(tmp_path, _production_inputs, _spied_compose):
    """A refire mint of a small m_plus plan composes through a staged sink and lands at or under cap minus slack."""
    _write_sizing(tmp_path)
    out = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL)
    assert out["refused"] is False
    assert out["staged_count"] > 0 and out["staged_bytes"] > 0
    assert out["total_bytes"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP - _SLACK, out
    assert all(c["staged_out"] is not None for c in _spied_compose)


def test_accumulated_revise_notes_are_staged_not_inlined(tmp_path, _production_inputs):
    """Sixty long carried notes ride a staged revise-notes file; the script carries no note prose and stays under the cap."""
    from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs

    _write_sizing(tmp_path)
    fragment, schemas = _load_review_inputs("plan")
    notes = [
        {"id": f"N{i}", "run": "warp-x-aaaaaa-20261209T000000-bbbbbb", "at": "2026-12-09T00:00:00Z", "retracted": None,
         "note": f"note-{i} marker-{i}-prose " + ("accumulated revise detail " * 120)}
        for i in range(1, 61)
    ]

    def compose(**extra):
        staged: dict[str, str] = {}
        script = ask_compose.compose_ask_script(
            staged_out=staged, repo_root=str(tmp_path), prompt=None, sizing_rel=_SIZING_REL, run_id="probe-notes",
            session_id=None, in_run_commit=True, review_roster_fragment=fragment, review_stage_schemas=schemas,
            plan_blitz_args=compose_size_probe._mint_plan_blitz_args(str(tmp_path), _SIZING_REL), **extra,
        )
        return script, staged

    script, staged = compose(carried_notes=notes)
    bare, _ = compose()
    assert "revise-notes" in staged and "marker-30-prose" in staged["revise-notes"]
    assert "marker-30-prose" not in script
    assert len(script.encode("utf-8")) <= emit._WORKFLOW_SCRIPT_BYTE_CAP - _SLACK
    assert len(script.encode("utf-8")) - len(bare.encode("utf-8")) < 40_000


def test_refire_probe_ranks_the_body_and_splits_the_other_body_lines_pool_by_source(tmp_path, _production_inputs):
    """`components` ranks the lifted-cap body largest first; `by_source` splits `other body lines` by `pool_source`."""
    from coordinator_core.ops.dispatch_emit import compose_size

    _write_sizing(tmp_path)
    out = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL)
    sizes = [c["bytes"] for c in out["components"]]
    names = [c["name"] for c in out["components"]]
    assert sizes == sorted(sizes, reverse=True) and "meta block" in names
    assert not any(n.startswith(compose_size.POOL_SOURCE_PREFIX) for n in names)
    pool = next(c["bytes"] for c in out["components"] if c["name"] == compose_size.POOL_NAME)
    assert out["by_source"] and sum(out["by_source"].values()) in range(pool - len(out["by_source"]), pool + 1)


def test_refire_probe_reports_whether_the_delivered_script_starts(tmp_path, _production_inputs):
    """`starts` is `node --check` of the delivered script: True for a composed mint, None when refused, and False for a broken script."""
    import shutil

    if shutil.which("node") is None:
        pytest.skip("node is not on PATH")
    _write_sizing(tmp_path)
    out = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL)
    assert out["refused"] is False and out["starts"] is True
    assert compose_size_probe._script_starts("const a = ;") is False
    assert compose_size_probe._script_starts("export const meta={};\nreturn await 1;\n") is True
    assert compose_size_probe._script_starts(None) is None


def test_refire_probe_shows_the_other_body_lines_pool_is_composer_code_not_plan_inflation(tmp_path, _production_inputs):
    """Plan text does not move the sizing's pool by 2%, the pool is not over a bare ask's by 2%, and `pool_top` lists pooled lines (each at most 4096 bytes) largest first.

    The bare bound is one-sided: a bare ask pools the sizing-scout intake lines a refire never composes, and wraps in one over-4KB block the planning lines a known arm pools."""
    import yaml

    from coordinator_core.ops.dispatch_emit import compose_size

    def measured():
        got = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL)
        return got, next(c["bytes"] for c in got["components"] if c["name"] == compose_size.POOL_NAME)

    _write_sizing(tmp_path)
    out, pool = measured()
    path = tmp_path / _SIZING_REL
    sizing = yaml.safe_load(path.read_text(encoding="utf-8"))
    text = "plan text " * 2000
    sizing.update(intent=text, pm_verbatim=text, acceptance_criteria=[text], prime_exit_criterion={"statement": text, "derived_from": "x"})
    path.write_text(yaml.safe_dump(sizing), encoding="utf-8")
    inflated, inflated_pool = measured()
    assert inflated["total_bytes"] > out["total_bytes"], "the inflated sizing reached no composed line, so this proves nothing"
    assert abs(inflated_pool - pool) <= 0.02 * pool
    assert out["pool_bare_bytes"] and pool - out["pool_bare_bytes"] <= 0.02 * pool
    sizes = [t["bytes"] for t in out["pool_top"]]
    assert sizes and sizes == sorted(sizes, reverse=True) and sizes[0] <= compose_size_probe._POOL_LINE_BYTE_CAP
    assert all(t["source"] and t["head"] for t in out["pool_top"])


def test_refire_probe_reports_whether_a_recorded_witness_total_is_reproduced(tmp_path, _production_inputs):
    """A witness total far above the compose is `reproduced: false` with its gap; one equal to the last-floor compose is reproduced; none reports no witness."""
    _write_sizing(tmp_path)
    none = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL)
    last = none["last_floor_total_bytes"]
    assert none["witness"] is None and last
    far = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL, witness_bytes=last + 200_000)
    assert far["witness"] == {"bytes": last + 200_000, "gap_bytes": 200_000, "reproduced": False}
    same = compose_size_probe.measure_sizing_refire(str(tmp_path), _SIZING_REL, witness_bytes=last)
    assert same["witness"] == {"bytes": last, "gap_bytes": 0, "reproduced": True}
