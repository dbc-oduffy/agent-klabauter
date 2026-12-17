"""dispatch.resume_paused on a wall_timeout halt marks the run resumed so the resume script's first stamp passes."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import halt_pauses, halt_resume_build, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RunHalted, read_run_stage, record_dir, write_run_stage_at

pytestmark = pytest.mark.complete

REL = "state/sizings/2026-12-16-wall-rearm.yaml"
RUN = "warp-2026-12-16-wall-rearm-20260101T000000-bbbbbb"
BASE = "b" * 40


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-rearm-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-12-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    def compose(root, run_id):
        (record_dir(root, run_id) / halt_resume_build.COMPOSED_SCRIPT_FILE).write_text("// script\n", encoding="utf-8")
        return "// script\n", ""

    monkeypatch.setattr(halt_resume_build, "recompose_script", compose)
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False})
    monkeypatch.setattr(halted_run, "fire_live", lambda root, run_id, since=None: False)
    from coordinator_core.warm import live_runs

    monkeypatch.setattr(live_runs, "run_owner_holds", lambda root, run_id: False)
    return tmp_path


def _halt(repo: Path, kind: str = "wall_timeout") -> Path:
    rd = record_dir(repo, RUN)
    write_run_stage_at(rd, "staged")
    halted_run.write_halt_marker(rd, halted=kind, sizing_rel=REL, run_base_sha=BASE)
    write_run_stage_at(rd, "halted")
    return rd


def _status(rd: Path) -> str:
    return halted_run.read_strict(rd)["status"]


def test_resume_paused_marks_a_wall_timeout_halt_resumed_and_the_gate_stamps(repo: Path) -> None:
    rd = _halt(repo)
    with pytest.raises(RunHalted):
        write_run_stage_at(rd, "staged")

    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)

    assert reply["exit_code"] == 0, reply
    assert reply["fire_args"]["runToken"]
    assert _status(rd) == halted_run.STATUS_RESUMED
    write_run_stage_at(rd, "staged")
    assert read_run_stage(repo, RUN)["stage"] == "staged"


def test_a_wall_timeout_halt_never_resumed_still_refuses_the_stamp(repo: Path) -> None:
    rd = _halt(repo)
    with pytest.raises(RunHalted):
        write_run_stage_at(rd, "staged")
    assert _status(rd) == halted_run.STATUS_HALTED


def test_a_refused_resume_leaves_the_marker_halted(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rd = _halt(repo)
    monkeypatch.setattr(halt_resume_build, "recompose_script", lambda root, run_id: (None, "no script"))

    reply = halt_pauses.resume_paused({"run_id": RUN}, repo)

    assert reply["exit_code"] == 1
    assert _status(rd) == halted_run.STATUS_HALTED
    with pytest.raises(RunHalted):
        write_run_stage_at(rd, "staged")


def test_a_foreign_fire_naming_resume_is_refused_and_the_marker_stays_halted(repo: Path) -> None:
    rd = _halt(repo)

    reply = halt_pauses.resume_paused({"run_id": RUN, "fire_id": "not-this-runs-fire"}, repo)

    assert reply["exit_code"] == 1
    assert _status(rd) == halted_run.STATUS_HALTED
    with pytest.raises(RunHalted):
        write_run_stage_at(rd, "staged")
