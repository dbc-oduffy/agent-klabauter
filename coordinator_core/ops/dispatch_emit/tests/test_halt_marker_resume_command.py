"""halted_run stamps `resume_command` on every halt marker it writes, and a stamped halt is a listed pause."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

REL = "state/sizings/2026-10-16-refire-c2.yaml"
RUN = "warp-2026-10-16-refire-c2-20260101T000000-aaaaaa"
KINDS = ("review_blocked", "criterion_not_met", "co_tenant_dependency", "ledger_rows_unstarted")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / "state" / "sizings").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    return tmp_path


@pytest.mark.parametrize("kind", KINDS)
def test_write_halt_marker_stamps_the_resume_command_and_lists_the_pause(repo: Path, kind: str) -> None:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted=kind, sizing_rel=REL)
    marker = halted_run.read_strict(rd)
    assert marker["resume_command"] == halt_pauses.resume_command_for(RUN)
    pauses = {p.run_id: p for p in halt_pauses.open_pauses(repo)}
    assert (pauses[RUN].halt_kind, pauses[RUN].resume_command) == (kind, marker["resume_command"])


def test_mark_halted_stamps_a_fresh_marker(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    halted_run.mark_halted(rd, REL)
    assert halted_run.read_strict(rd)["resume_command"] == halt_pauses.resume_command_for(RUN)


def test_mark_halted_stamps_a_given_marker_lacking_one_and_keeps_a_stamped_one(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    halted_run.mark_halted(rd, REL, {"sizing_rel": REL, "halted": "criterion_not_met"})
    assert halted_run.read_strict(rd)["resume_command"] == halt_pauses.resume_command_for(RUN)
    halted_run.mark_halted(rd, REL, {"sizing_rel": REL, "resume_command": "custom resume"})
    assert halted_run.read_strict(rd)["resume_command"] == "custom resume"


def test_an_unsized_halt_stamps_the_resubmit_guidance_and_a_sized_one_keeps_resume_paused(repo: Path) -> None:
    unsized = record_dir(repo, "warp-2026-12-08-unsized-20261208T000000-cccccc")
    unsized.mkdir(parents=True)
    (unsized / "relayed-ask.md").write_text("the original ask", encoding="utf-8")
    halted_run.write_halt_marker(unsized, halted="criterion_not_met", sizing_rel=None)
    stamped = halted_run.read_strict(unsized)["resume_command"]
    assert halt_pauses.RESUME_PAUSED_OP not in stamped and "engine_ask.submit" in stamped
    sized = record_dir(repo, RUN)
    halted_run.write_halt_marker(sized, halted="criterion_not_met", sizing_rel=REL)
    assert halted_run.read_strict(sized)["resume_command"] == halt_pauses.resume_command_for(RUN)
