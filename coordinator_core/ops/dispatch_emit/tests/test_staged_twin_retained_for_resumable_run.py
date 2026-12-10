"""A staged twin of a resumable run survives the pruners; a missing one is recomposed by dispatch.resume_paused."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from coordinator_core.ops.dispatch_emit import ask_compose, halt_pauses, halt_resume_build, halted_run
from coordinator_core.ops.dispatch_emit import launcher_staged_twin as twin
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.workflow_watch import stall

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
BLITZ = "export const meta = { phases: [{ title: 'Plan' }] };\nreturn { ready: [] };\n"
BASE = "a" * 40
SHAS = [c * 64 for c in "bcde"]
FAR_FUTURE = 4_000_000_000.0


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ask_compose, "_read_plan_blitz", lambda: BLITZ)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    doc = {
        "schema": "sizing-object", "intent": "build the op", "estimate": {"tshirt": "XS", "provisional": True},
        "route": "dispatch", "detents": [], "fork": None, "xl_exit": None, "status": "sized",
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "pm_verbatims": [{"turn": 1, "text": "build the op"}],
        "interaction_mode": "pm", "deliverable_id": "dlv-refire-abc123",
        "exit_criterion": {"statement": "done", "accepted": {"pm_quote": "yes", "on": "2026-10-16", "mode": "pm"}},
    }
    (tmp_path / REL).write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return tmp_path


def _halt(repo: Path, run_id: str = RUN) -> Path:
    rd = record_dir(repo, run_id)
    halted_run.write_halt_marker(rd, halted="criterion_not_met", sizing_rel=REL, run_base_sha=BASE)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "halted"}), encoding="utf-8")
    return rd


def _twin(repo: Path, run_id: str, sha: str, *, mtime: float, receipt: bool = True) -> Path:
    path = repo / "scratch" / "warp" / f"{run_id}.staged-{sha}.workflow.mjs"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("// twin\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    if receipt:
        path.with_name(path.name + ".emitted.json").write_text("{}", encoding="utf-8")
    return path


def test_sweep_keeps_an_expired_twin_of_a_halted_run(repo: Path) -> None:
    _halt(repo)
    kept = _twin(repo, RUN, SHAS[0], mtime=1000.0)
    assert twin.sweep_expired_twins(repo, now=FAR_FUTURE) == 0
    assert kept.is_file()


@pytest.mark.parametrize("terminal", ["landed-stage", "landed-marker", "closed-marker", "superseded-marker", "abandoned", "no-record"])
def test_sweep_still_removes_an_expired_twin_of_a_run_that_cannot_resume(repo: Path, terminal: str) -> None:
    rd = record_dir(repo, RUN)
    if terminal == "landed-stage":
        _halt(repo)
        (rd / "run-stage.json").write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    elif terminal == "abandoned":
        halted_run.write_halt_marker(rd, halted="abandoned", sizing_rel=REL, run_base_sha=BASE)
    elif terminal != "no-record":
        _halt(repo)
        marker = json.loads((rd / halted_run.HALTED_FILE).read_text(encoding="utf-8"))
        marker["status"] = terminal.split("-")[0]
        (rd / halted_run.HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
    gone = _twin(repo, RUN, SHAS[0], mtime=1000.0)
    assert twin.sweep_expired_twins(repo, now=FAR_FUTURE) == 1
    assert not gone.exists()


def test_sweep_keeps_the_twin_when_the_run_state_is_unreadable(repo: Path) -> None:
    rd = _halt(repo)
    (rd / halted_run.HALTED_FILE).write_text("{not json", encoding="utf-8")
    kept = _twin(repo, RUN, SHAS[0], mtime=1000.0)
    assert twin.sweep_expired_twins(repo, now=FAR_FUTURE) == 0
    assert kept.is_file()


def test_prune_keeps_every_receipted_twin_of_a_resumable_run_and_drops_receiptless_ones(repo: Path) -> None:
    _halt(repo)
    twins = [_twin(repo, RUN, sha, mtime=1000.0 + i) for i, sha in enumerate(SHAS[:3])]
    receiptless = _twin(repo, RUN, SHAS[3], mtime=1500.0, receipt=False)
    twin._prune_run(repo, RUN, SHAS[2])
    assert all(p.is_file() for p in twins)
    assert not receiptless.exists()


def test_prune_bound_still_applies_once_the_run_has_landed(repo: Path) -> None:
    rd = _halt(repo)
    (rd / "run-stage.json").write_text(json.dumps({"stage": "landed"}), encoding="utf-8")
    twins = [_twin(repo, RUN, sha, mtime=1000.0 + i) for i, sha in enumerate(SHAS)]
    twin._prune_run(repo, RUN, SHAS[3])
    assert [p.is_file() for p in twins] == [False, True, True, True]


def test_a_halted_run_with_a_missing_twin_is_told_to_resume_paused_not_resume_from_run_id(repo: Path) -> None:
    _halt(repo)
    script = (repo / "scratch" / "warp" / f"{RUN}.staged-{SHAS[0]}.workflow.mjs").as_posix()
    call = stall.halted_refire_call(script)
    assert call == halt_pauses.resume_command_for(RUN)
    assert "resumeFromRunId" not in stall.render_resume_call("wf_abc", script, None)
    assert halt_pauses.RESUME_PAUSED_OP in stall.render_resume_call("wf_abc", script, None)


def test_a_halted_run_with_its_twin_present_keeps_the_marker_remedy(repo: Path) -> None:
    _halt(repo)
    present = _twin(repo, RUN, SHAS[0], mtime=1000.0)
    call = stall.halted_refire_call(present.as_posix())
    assert call and call != halt_pauses.resume_command_for(RUN)


def test_a_missing_twin_of_a_run_that_is_not_halted_gets_no_resume_paused_remedy(repo: Path) -> None:
    rd = _halt(repo)
    assert halted_run.mark_resumed(rd)
    script = (repo / "scratch" / "warp" / f"{RUN}.staged-{SHAS[0]}.workflow.mjs").as_posix()
    assert stall.halted_refire_call(script) is None


def test_resume_paused_recomposes_a_script_deleted_by_hand(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(halt_pauses, "_native_resume_fields", lambda s, a, r: {"native": False, "no_native_path": "headless"})
    rd = _halt(repo)
    first = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert first["exit_code"] == 0, first
    script = rd / halt_resume_build.COMPOSED_SCRIPT_FILE
    script.unlink()
    assert not script.exists()
    again = halt_pauses.resume_paused({"run_id": RUN}, repo)
    assert again["exit_code"] == 0, again
    assert Path(again["script_path"]) == script and script.is_file()
