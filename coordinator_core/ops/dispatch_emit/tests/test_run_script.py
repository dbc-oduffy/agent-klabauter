"""run_script_path: a resumed run's record names its resume script; any other run keeps the scratch path."""

from __future__ import annotations

import pytest

from coordinator_core.ops.dispatch_emit import halt_resume_build, run_script
from coordinator_core.ops.dispatch_emit.run_script import run_script_path

RUN = "warp-2026-12-08-resume-demo-20261208T000000-aaaaaa"


def test_resume_script_file_name_matches_the_producer():
    assert run_script.RESUME_SCRIPT_FILE == halt_resume_build.COMPOSED_SCRIPT_FILE


def test_resumed_run_resolves_to_the_resume_script(tmp_path):
    rd = tmp_path / "state" / "warp" / RUN
    rd.mkdir(parents=True)
    (rd / "resume-script.workflow.mjs").write_text("x", encoding="utf-8")
    assert run_script_path(tmp_path, RUN) == f"state/warp/{RUN}/resume-script.workflow.mjs"


def test_run_without_a_resume_script_keeps_the_scratch_path(tmp_path):
    (tmp_path / "state" / "warp" / RUN).mkdir(parents=True)
    assert run_script_path(tmp_path, RUN) == f"scratch/warp/{RUN}.workflow.mjs"


def test_missing_record_dir_keeps_the_scratch_path(tmp_path):
    assert run_script_path(tmp_path, RUN) == f"scratch/warp/{RUN}.workflow.mjs"


def test_resume_script_beside_a_scratch_script_still_wins(tmp_path):
    rd = tmp_path / "state" / "warp" / RUN
    rd.mkdir(parents=True)
    (rd / "resume-script.workflow.mjs").write_text("x", encoding="utf-8")
    scratch = tmp_path / "scratch" / "warp"
    scratch.mkdir(parents=True)
    (scratch / f"{RUN}.workflow.mjs").write_text("old", encoding="utf-8")
    assert run_script_path(tmp_path, RUN).endswith("resume-script.workflow.mjs")


def test_unsafe_run_id_is_refused(tmp_path):
    with pytest.raises(ValueError):
        run_script_path(tmp_path, "../escape")


def _resumed_root(tmp_path):
    rd = tmp_path / "state" / "warp" / RUN
    rd.mkdir(parents=True)
    (rd / "resume-script.workflow.mjs").write_text("x", encoding="utf-8")
    return tmp_path


def _fires(monkeypatch, *scripts):
    from coordinator_core.ops.dispatch_emit import staged_stall

    records = [(None, {"run_id": RUN, "script_path": s}) for s in scripts]
    monkeypatch.setattr(staged_stall, "fire_records_for_run", lambda root, run_id: records)


SCRATCH = f"scratch/warp/{RUN}.workflow.mjs"
RESUME = f"state/warp/{RUN}/resume-script.workflow.mjs"


def test_recorded_path_follows_the_resume_script_when_it_ran_last(tmp_path, monkeypatch):
    root = _resumed_root(tmp_path)
    _fires(monkeypatch, f"/abs/{RESUME}", f"/abs/{SCRATCH}")
    assert run_script.recorded_script_path(root, RUN, SCRATCH) == RESUME


def test_recorded_path_keeps_the_caller_path_when_a_fresh_refire_ran_after_the_resume(tmp_path, monkeypatch):
    root = _resumed_root(tmp_path)
    _fires(monkeypatch, f"/abs/{SCRATCH}", f"/abs/{RESUME}")
    assert run_script.recorded_script_path(root, RUN, SCRATCH) == SCRATCH


def test_recorded_path_without_fire_records_uses_the_resume_file_and_without_run_id_the_caller(tmp_path, monkeypatch):
    root = _resumed_root(tmp_path)
    _fires(monkeypatch)
    assert run_script.recorded_script_path(root, RUN, SCRATCH) == RESUME
    assert run_script.recorded_script_path(root, None, SCRATCH) == SCRATCH
