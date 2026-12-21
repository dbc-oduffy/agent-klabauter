"""A refire carrying large revise notes composes under the runner cap, and an over-cap refusal names the carried component.

Production form: `ask_compose.compose_ask_script` over a size L, route plan sizing with the staged-prompt sink, the
refire shape (`carried_notes`, `prior_run_ids`) measured through `ask_script_bytes_probe.fresh_l_plan`.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.benchmarks import ask_script_bytes_probe as probe
from coordinator_core.ops.dispatch_emit import ask_compose, ask_plan_blitz, ask_roadmap, emit, prompt_fragments
from coordinator_core.ops.dispatch_emit.ask_staged_prompts import deliver_script
from coordinator_core.ops.dispatch_emit.compose_size import ASK_SCRIPT_CEILING_BYTES
from coordinator_core.ops.dispatch_emit.emission_receipt import _load_review_inputs
from coordinator_core.ops.dispatch_emit.tests.test_ask_script_byte_headroom import _PLUGIN_ROOT

NOTE_COUNT = 60
NOTE_WORDS = 800
BOUNDED_DELTA = 16_000


def _large_notes(count: int) -> list[dict]:
    return [
        {
            "id": f"N{i + 1}", "note": f"Note {i}: " + " ".join(f"w{(i * 7919 + j * 104729) % 99991}" for j in range(NOTE_WORDS)),
            "at": "2026-11-25T21:00:09Z", "run": f"probe-run-{i % 4}", "retracted": None,
        }
        for i in range(count)
    ]


@pytest.fixture(scope="module")
def first_fire() -> dict:
    return probe.fresh_l_plan(plugin_root=_PLUGIN_ROOT)


@pytest.fixture(scope="module")
def refire_large_notes() -> dict:
    original = probe.refire_notes
    probe.refire_notes = _large_notes
    try:
        return probe.fresh_l_plan(notes=NOTE_COUNT, plugin_root=_PLUGIN_ROOT)
    finally:
        probe.refire_notes = original


def test_refire_with_large_carried_notes_stays_under_the_ceiling(refire_large_notes):
    assert refire_large_notes["total"] <= ASK_SCRIPT_CEILING_BYTES
    assert refire_large_notes["total"] <= emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_refire_composes_no_larger_than_its_first_fire_plus_a_bounded_delta(first_fire, refire_large_notes):
    delta = refire_large_notes["total"] - first_fire["total"]
    assert delta <= BOUNDED_DELTA, f"refire grew {delta} bytes over its first fire for {NOTE_COUNT} notes"


def test_carried_notes_never_pool_under_other_body_lines(refire_large_notes):
    names = {c["name"] for c in refire_large_notes["components"]}
    assert "other body lines" in names
    assert all(c["bytes"] < 100_000 for c in refire_large_notes["components"] if c["name"].startswith("carried "))


REPO_ROOT = Path(__file__).resolve().parents[4]
SIZING_192973 = "state/sizings/2026-12/2026-12-08-relay-argv-verbatim-check-192973.yaml"


def _compose_real_sizing(monkeypatch, *, hoist: bool) -> str:
    """`compose_ask_script` over the tracked 192973 sizing at the real cap with a staged-prompt sink and a refire's carried notes."""
    fragment, schemas = _load_review_inputs("plan")
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", hoist)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT or "")
    return ask_compose.compose_ask_script(
        repo_root=REPO_ROOT.as_posix(), prompt=None, sizing_rel=SIZING_192973, run_id="run-192973-refire", session_id=None,
        script_path="scratch/warp/x.mjs", in_run_commit=True, writes=["a/b.py"], staged_out={},
        carried_notes=_large_notes(3), prior_run_ids=probe.REFIRE_PRIOR_RUN_IDS[:1], restore_evicted_run=True,
        plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT),
        roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(_PLUGIN_ROOT),
        review_roster_fragment=fragment, review_stage_schemas=schemas,
    )


def test_the_192973_sizing_refire_composes_hoisted_under_the_runner_cap(monkeypatch):
    script = deliver_script(_compose_real_sizing(monkeypatch, hoist=True))
    size = len(script.encode("utf-8"))
    assert size <= ASK_SCRIPT_CEILING_BYTES, f"192973 refire composes to {size} bytes; ceiling {ASK_SCRIPT_CEILING_BYTES}"
    assert size <= emit._WORKFLOW_SCRIPT_BYTE_CAP


def test_the_192973_sizing_refire_unhoisted_either_fits_or_names_the_pool_and_its_sources(monkeypatch):
    """The hook's first attempt composes unhoisted; an over-cap refusal there names the pool and splits it by source."""
    try:
        script = deliver_script(_compose_real_sizing(monkeypatch, hoist=False))
    except ask_compose.AskComposeRefused as exc:
        text = str(exc)
        assert "largest inlined component" in text
        if "largest inlined component other body lines (" in text:
            assert "by source:" in text
    else:
        assert len(script.encode("utf-8")) <= emit._WORKFLOW_SCRIPT_BYTE_CAP


def _compose_with_writes(tmp_path, monkeypatch, count: int) -> str | None:
    """The refusal text composing a refire whose write set has `count` paths at the real cap, or None."""
    rel = "state/sizings/2026-12/refire-writes-cap.yaml"
    sizing = tmp_path / rel
    sizing.parent.mkdir(parents=True)
    sizing.write_text(
        yaml.safe_dump({"estimate": {"tshirt": "L"}, "route": "plan", "status": "routed", "intent": "refire writes cap"}),
        encoding="utf-8",
    )
    fragment, schemas = _load_review_inputs("plan")
    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", True)
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", _PLUGIN_ROOT or "")
    try:
        ask_compose.compose_ask_script(
            repo_root=tmp_path.as_posix(), prompt=None, sizing_rel=rel, run_id="run-refire-writes-cap", session_id=None,
            script_path="scratch/warp/x.mjs", in_run_commit=True,
            writes=[f"src/module_{i}/deep/path/file_{i}.cpp" for i in range(count)], staged_out={},
            carried_notes=_large_notes(3), prior_run_ids=probe.REFIRE_PRIOR_RUN_IDS[:1], restore_evicted_run=True,
            plan_blitz_text=ask_plan_blitz.load_plan_blitz_text(_PLUGIN_ROOT),
            roadmap_blitz_text=ask_roadmap.load_roadmap_blitz_text(_PLUGIN_ROOT),
            review_roster_fragment=fragment, review_stage_schemas=schemas,
        )
    except ask_compose.AskComposeRefused as exc:
        return str(exc)
    return None


def test_a_refire_whose_write_set_outgrows_the_cap_is_refused_naming_the_writes_component(tmp_path, monkeypatch):
    refused = _compose_with_writes(tmp_path, monkeypatch, 10_000)
    assert refused is not None and "composed ask script is over the Workflow runner's" in refused
    assert "largest inlined component carried writes list" in refused


def test_a_refire_with_an_ordinary_write_set_composes(tmp_path, monkeypatch):
    assert _compose_with_writes(tmp_path, monkeypatch, 20) is None


def _recording_emit(monkeypatch, replies: list) -> list:
    """Replace `op._dispatch_emit`; each call logs `prompt_fragments.HOIST_ENABLED` and answers the next of `replies` in order."""
    from coordinator_core.ops.dispatch_emit import op

    seen: list = []

    def fake(params, repo_root):
        seen.append(prompt_fragments.HOIST_ENABLED)
        return replies[len(seen) - 1]

    monkeypatch.setattr(op, "_dispatch_emit", fake)
    return seen


def _sizing(tmp_path, route: str) -> str:
    rel = f"state/sizings/2026-12/hoist-first-{route}.yaml"
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump({"estimate": {"tshirt": "M"}, "route": route, "status": "routed", "intent": "hoist first"}), encoding="utf-8")
    return rel


def test_a_plan_route_sizing_composes_hoisted_in_its_one_emit(tmp_path, monkeypatch):
    from coordinator_core.hooks import submit_engine_ask as hook

    seen = _recording_emit(monkeypatch, [{"run_id": "r", "path": "p"}])
    out = hook._emit_once({"sizing_path": _sizing(tmp_path, "plan")}, tmp_path)
    assert out["path"] == "p"
    assert seen == [True]
    assert prompt_fragments.HOIST_ENABLED is False  # the suite default, restored on exit


def test_a_dispatch_route_sizing_emits_once_unhoisted_and_never_reruns_over_the_cap(tmp_path, monkeypatch):
    from coordinator_core.hooks import submit_engine_ask as hook

    seen = _recording_emit(monkeypatch, [{"run_id": "r", "path": "p"}])
    hook._emit_once({"sizing_path": _sizing(tmp_path, "dispatch")}, tmp_path)
    assert seen == [False]

    over = {"error": "composed ask script is over the Workflow runner's 524288-byte cap: 600000 bytes"}
    seen = _recording_emit(monkeypatch, [over, {"run_id": "r", "path": "p"}])
    out = hook._emit_once({"sizing_path": _sizing(tmp_path, "dispatch")}, tmp_path)
    assert out == over
    assert seen == [False]


def _finish_args() -> tuple:
    return (["  const _x = 1;", "  return { ok: true };"], "state/m.json", "d", ["Phase"])


def test_the_compose_size_check_hoists_inside_its_one_compose_when_over_the_runner_cap(monkeypatch):
    """Over the cap unhoisted: the pass reruns from the same body lines hoisted, restores the flag, and returns that script."""
    seen: list = []

    def fake_pass(*args, **kwargs):
        seen.append(prompt_fragments.HOIST_ENABLED)
        if not prompt_fragments.HOIST_ENABLED:
            raise ask_compose._OverCap("over the 100-byte cap")
        return "HOISTED", 90

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(emit, "runner_byte_cap", lambda: 100)
    monkeypatch.setattr(ask_compose, "_finish_script_pass", fake_pass)
    assert ask_compose._finish_script(*_finish_args()) == "HOISTED"
    assert seen == [False, True]
    assert prompt_fragments.HOIST_ENABLED is False


def test_a_script_that_binding_would_grow_past_the_cap_is_hoisted_not_refused(monkeypatch):
    """Both sides: within the bind margin of the cap hoists; below it composes unhoisted, one pass."""
    seen: list = []

    def fake_pass(*args, **kwargs):
        seen.append(prompt_fragments.HOIST_ENABLED)
        return ("HOISTED", 60_000) if prompt_fragments.HOIST_ENABLED else ("PLAIN", 99_000)

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(emit, "runner_byte_cap", lambda: 100_000)
    monkeypatch.setattr(ask_compose, "_finish_script_pass", fake_pass)
    assert ask_compose._finish_script(*_finish_args()) == "HOISTED"
    assert seen == [False, True]

    seen.clear()
    monkeypatch.setattr(emit, "runner_byte_cap", lambda: 1_000_000)
    assert ask_compose._finish_script(*_finish_args()) == "PLAIN"
    assert seen == [False]


def test_a_script_over_the_cap_even_hoisted_is_still_refused_and_restores_the_flag(monkeypatch):
    def fake_pass(*args, **kwargs):
        raise ask_compose._OverCap("over the 100-byte cap")

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(emit, "runner_byte_cap", lambda: 100)
    monkeypatch.setattr(ask_compose, "_finish_script_pass", fake_pass)
    with pytest.raises(ask_compose.AskComposeRefused):
        ask_compose._finish_script(*_finish_args())
    assert prompt_fragments.HOIST_ENABLED is False


def test_a_preferred_size_overflow_is_left_to_the_stage_tiers_unhoisted(monkeypatch):
    seen: list = []

    def fake_pass(*args, **kwargs):
        seen.append(prompt_fragments.HOIST_ENABLED)
        raise ask_compose._OverCap("over the preferred size", (50, "S"), "S")

    monkeypatch.setattr(prompt_fragments, "HOIST_ENABLED", False)
    monkeypatch.setattr(emit, "runner_byte_cap", lambda: 100)
    monkeypatch.setattr(ask_compose, "_finish_script_pass", fake_pass)
    with pytest.raises(ask_compose._OverCap):
        ask_compose._finish_script(*_finish_args())
    assert seen == [False]
