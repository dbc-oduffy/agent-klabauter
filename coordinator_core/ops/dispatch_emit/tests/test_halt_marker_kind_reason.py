"""write_halt_marker derives a reason from the halt kind when none is passed."""
from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

RUN = "ask-20261201T000000-aaaaaa"


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / ".git").mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(halted_run, "_RESUME_SPAWNER", lambda root, run_id: None)
    return tmp_path


@pytest.mark.parametrize("kind", ["ledger-check", "commit", "judge_missing", "rag_corpus_down", "exec_refused", "scout_no_shell_call", "fire_ended", "some-unknown-kind"])
def test_no_reason_gets_a_kind_derived_reason(repo: Path, kind: str) -> None:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted=kind, sizing_rel=None, marker_only=True)
    reason = halted_run.read_strict(rd)["reason"]
    assert reason and "no reason recorded" not in reason
    assert reason == halted_run.halt_reason_for(kind)


def test_a_passed_reason_is_kept_verbatim(repo: Path) -> None:
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="ledger-check", sizing_rel=None, marker_only=True, reason="my reason")
    assert halted_run.read_strict(rd)["reason"] == "my reason"


@pytest.mark.parametrize("kind", ["research", "review_blocked", "ledger-check", "some-unknown-kind"])
def test_land_run_halt_forwards_returned_detail_for_any_kind(kind: str) -> None:
    from coordinator_core.ops.dispatch_emit.land_run_halt import _held_reason

    assert _held_reason({"halted": kind, "reason": "stage X returned:  the real cause"}) == "stage X returned: the real cause"
    assert _held_reason({"halted": kind, "detail": "only detail"}) == "only detail"
    assert _held_reason({"halted": kind}) is None


def test_commit_writer_shares_the_detail_rule_with_land_run_halt() -> None:
    from coordinator_core.ops.dispatch_emit import halted_record_commit, land_run_halt

    assert halted_record_commit._held_reason({"halted": "research", "reason": "the real cause"}) == "the real cause"
    assert halted_record_commit._held_reason({"halted": "research"}) is None
    assert land_run_halt._held_reason({"halted": "research", "reason": "the real cause"}) == "the real cause"


def test_unknown_kind_names_the_stage() -> None:
    assert halted_run.halt_reason_for("zzz") == "run halted at stage zzz; the halting stage gave no detail"


def test_a_marker_carries_the_resume_command_halt_pauses_reads(repo: Path) -> None:
    from coordinator_core.ops.dispatch_emit import halt_pauses

    rel = "state/sizings/s.yaml"
    (repo / "state" / "sizings").mkdir(parents=True)
    (repo / rel).write_text("schema: sizing-object\n", encoding="utf-8")
    rd = record_dir(repo, RUN)
    halted_run.write_halt_marker(rd, halted="usage_limit", sizing_rel=rel, marker_only=True)
    marker = halted_run.read_strict(rd)
    assert marker["resume_command"] == halt_pauses.resume_command_for(RUN)
