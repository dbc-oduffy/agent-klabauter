"""A resumed run reads its sizing, plan and handoff from the copies pinned in its state/warp record."""

from __future__ import annotations

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, op, run_pins, sizing_fire
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halted_run import write_halt_marker
from coordinator_core.ops.dispatch_emit.sizing_fire import SizingFireRefused, load_sizing

pytestmark = pytest.mark.complete

REL = "state/sizings/2026-10-16-pinned-resume.yaml"
PLAN = "docs/plans/2026-10/2026-10-16-pinned-resume.md"
HANDOFF = "state/handoffs/2026-10/2026-10-16-pinned-resume.md"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("COORDINATOR_SESSION_ID", "11111111-2222-3333-4444-555555555555")
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-pinned-abc123",
        "plan": PLAN, "baton": HANDOFF,
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    for rel, text in (
        (REL, yaml.safe_dump(doc, sort_keys=False)),
        (PLAN, "# plan\n"),
        (HANDOFF, "---\nhandoff_id: h-1\ndeliverable_id: dlv-pinned-abc123\n---\n# baton\n"),
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    return tmp_path


def _first_fire_then_halt(repo):
    run_id = op._dispatch_emit({"ask": True, "sizing_path": REL}, repo_root=repo)["run_id"]
    write_halt_marker(record_dir(repo, run_id), halted="criterion", sizing_rel=REL)
    return run_id


def _drop_originals(repo):
    for rel in (REL, PLAN, HANDOFF):
        (repo / rel).unlink()


def test_the_first_fire_pins_sizing_plan_and_handoff_into_the_run_record(repo):
    run_id = _first_fire_then_halt(repo)
    held = run_pins.pin(repo, run_id, {})
    assert {k: v["rel"] for k, v in held.items()} == {"sizing": REL, "plan": PLAN, "handoff": HANDOFF}
    assert all(v["path"].is_file() for v in held.values())


def test_a_resume_with_the_originals_gone_succeeds_and_names_the_pinned_paths(repo):
    run_id = _first_fire_then_halt(repo)
    _drop_originals(repo)
    reply = op._dispatch_emit({"sizing_path": REL, "resume_run_id": run_id}, repo_root=repo)
    assert reply["run_id"] == run_id
    pinned = reply["pinned_records"]
    assert set(pinned) == {"sizing", "plan", "handoff"}
    for kind, rel in (("sizing", REL), ("plan", PLAN), ("handoff", HANDOFF)):
        assert pinned[kind]["rel"] == rel
        assert pinned[kind]["path"].startswith(f"state/warp/{run_id}/pinned/")
        assert (repo / pinned[kind]["path"]).is_file()


def test_a_resume_without_pins_still_refuses_the_missing_sizing(repo):
    run_id = _first_fire_then_halt(repo)
    _drop_originals(repo)
    import shutil

    shutil.rmtree(record_dir(repo, run_id) / run_pins.PINNED_DIR)
    with pytest.raises(SizingFireRefused, match="sizing-object not found on disk"):
        op._dispatch_emit({"sizing_path": REL, "resume_run_id": run_id}, repo_root=repo)


def test_load_sizing_reads_the_pinned_copy_only_for_the_run_named(repo):
    run_id = _first_fire_then_halt(repo)
    _drop_originals(repo)
    assert load_sizing(repo, REL, run_id=run_id)["deliverable_id"] == "dlv-pinned-abc123"
    with pytest.raises(SizingFireRefused, match="sizing-object not found on disk"):
        load_sizing(repo, REL)
    with pytest.raises(SizingFireRefused, match="sizing-object not found on disk"):
        load_sizing(repo, REL, run_id="warp-other-20260101T000000-aaaaaa")


def test_the_pin_scope_does_not_outlive_the_emit(repo):
    run_id = _first_fire_then_halt(repo)
    _drop_originals(repo)
    op._dispatch_emit({"sizing_path": REL, "resume_run_id": run_id}, repo_root=repo)
    assert sizing_fire.RESUME_PIN_RUN_ID.get() is None
