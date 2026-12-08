"""A refire stage reports or refuses every unfinished spine row it does not stage."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import ask_stage, resume_snapshot, run_notes
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import (
    PLAN_REL,
    RUN,
    _plan,
    _row,
    _stage,
)
from pathlib import Path
import pytest

REASON = "landed outside the executor at abc"


def _notes(tmp_path) -> Path:
    return record_dir(tmp_path, RUN) / "notes.jsonl"


def _manifest(tmp_path) -> Path:
    return record_dir(tmp_path, RUN) / "manifest.json"


def _drop_ids(tmp_path):
    return [e["id"] for e in run_notes.drop_entries(_notes(tmp_path))]


def test_reasoned_drop_stages_records_and_does_not_duplicate(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA"], ["F3"], reasons={"FA": REASON})
    reply = _stage(tmp_path, ["F3"])
    assert "error" not in reply
    assert reply["dropped_rows"] == [{"id": "FA", "reason": REASON}]
    assert _drop_ids(tmp_path) == ["FA"]
    reply = _stage(tmp_path, ["F3"])
    assert "error" not in reply
    assert _drop_ids(tmp_path) == ["FA"]


def test_unreasoned_drop_refuses_naming_rows_and_writes_no_manifest(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3") + _row("F4"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA", "F4"], ["F3"])
    reply = _stage(tmp_path, ["F3"])
    assert reply["error"].startswith("ROWS-DROPPED-WITHOUT-REASON")
    assert "FA" in reply["error"] and "F4" in reply["error"]
    assert not _manifest(tmp_path).exists()
    assert not _notes(tmp_path).exists()


def test_coded_row_in_not_to_run_needs_no_reason(tmp_path: Path) -> None:
    _plan(tmp_path, _row("C1", "  disposition: coded\n") + _row("F3"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["C1"], ["F3"])
    reply = _stage(tmp_path, ["F3"])
    assert "error" not in reply
    assert "dropped_rows" not in reply
    assert not _notes(tmp_path).exists()


def test_owed_row_is_reported_without_a_drop_line(tmp_path: Path) -> None:
    _plan(tmp_path, _row("E9", "  performer: em\n") + _row("F3"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["F3", "E9"])
    reply = _stage(tmp_path, ["F3", "E9"])
    assert "error" not in reply
    assert [o["id"] for o in reply["owed"]] == ["E9"]
    assert "dropped_rows" not in reply
    assert not _notes(tmp_path).exists()


def test_no_snapshot_exact_only_rows_records_the_other_open_rows(tmp_path: Path) -> None:
    _plan(tmp_path, _row("A") + _row("B") + _row("C"))
    reply = _stage(tmp_path, ["A"])
    assert "error" not in reply
    assert {d["id"] for d in reply["dropped_rows"]} == {"B", "C"}
    assert {d["reason"] for d in reply["dropped_rows"]} == {"outside the caller's only_rows"}
    assert sorted(_drop_ids(tmp_path)) == ["B", "C"]


def test_overlap_refusal_leaves_no_drop_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(root, run_id, paths):
        raise ask_stage.AskStageError("WRITE-OVERLAP: refused")

    _plan(tmp_path, _row("FA") + _row("F3"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA"], ["F3"], reasons={"FA": REASON})
    monkeypatch.setattr(ask_stage, "_refuse_live_write_overlap", refuse)
    reply = _stage(tmp_path, ["F3"])
    assert reply["error"].startswith("WRITE-OVERLAP")
    assert not _notes(tmp_path).exists()
    assert not _manifest(tmp_path).exists()


def test_retired_resume_id_is_reported_without_refusal_or_line(tmp_path: Path) -> None:
    _plan(tmp_path, _row("F3"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, [], ["F3", "GONE"])
    reply = _stage(tmp_path, ["F3", "GONE"])
    assert "error" not in reply
    assert reply["retired_resume_rows"] == ["GONE"]
    assert not _notes(tmp_path).exists()


def test_drop_lines_are_never_notes(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA"], ["F3"], reasons={"FA": REASON})
    _stage(tmp_path, ["F3"])
    assert run_notes.entries(_notes(tmp_path), RUN) == []
    assert json.loads(_notes(tmp_path).read_text().splitlines()[0])["staging_drop"] == "FA"


def test_refusal_names_only_workflow_revise_parameters(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA"], ["F3"])
    error = _stage(tmp_path, ["F3"])["error"]
    assert "workflow.revise" in error and "order_rows" in error and "credit_chunks" in error
    assert '"order_rows": ["FA"]' in error and f'"run_id": "{RUN}"' in error
    assert "only_rows" not in error and "rewrite the resume snapshot" not in error


PRIOR = "r0"
NODE_A = "pkg/tests/test_a.py::test_one"
NODE_B = "pkg/tests/test_b.py::test_two[x]"


def _prior_return(tmp_path: Path, text: str) -> None:
    from coordinator_core.ops.dispatch_emit import row_returns

    row_returns.write(record_dir(tmp_path, PRIOR), {"FA": text})
    resume_snapshot.write(tmp_path, RUN, PLAN_REL, ["FA"], ["F3"], kept_run=PRIOR)


def _rule(tmp_path: Path, *nodeids: str) -> None:
    ruled = record_dir(tmp_path, RUN)
    ruled.mkdir(parents=True, exist_ok=True)
    (ruled / "pre_existing_ruled.jsonl").write_text(
        "".join(json.dumps({"nodeid": n, "reason": "red at base", "at": "t"}) + "\n" for n in nodeids),
        encoding="utf-8",
    )


def test_partial_row_red_only_on_ruled_pre_existing_tests_is_reasoned(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    _prior_return(tmp_path, f"PARTIAL: FA\nfailing: {NODE_A}, {NODE_B}.")
    _rule(tmp_path, NODE_A, NODE_B)
    reply = _stage(tmp_path, ["F3"])
    assert "error" not in reply
    [drop] = reply["dropped_rows"]
    assert drop["id"] == "FA" and drop["reason"].startswith("PARTIAL; only red is ruled pre_existing: " + NODE_A)
    assert "red at base" in drop["reason"]


def test_partial_row_with_an_unruled_red_stays_refused(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    _prior_return(tmp_path, f"PARTIAL: FA\nfailing: {NODE_A}, {NODE_B}")
    _rule(tmp_path, NODE_A)
    assert _stage(tmp_path, ["F3"])["error"].startswith("ROWS-DROPPED-WITHOUT-REASON")


def test_ruled_red_without_a_partial_head_or_nodeid_stays_refused(tmp_path: Path) -> None:
    _plan(tmp_path, _row("FA") + _row("F3"))
    _rule(tmp_path, NODE_A)
    _prior_return(tmp_path, f"BLOCKED: FA\nfailing: {NODE_A}")
    assert _stage(tmp_path, ["F3"])["error"].startswith("ROWS-DROPPED-WITHOUT-REASON")
    _prior_return(tmp_path, "PARTIAL: FA\nthe tests were red")
    assert _stage(tmp_path, ["F3"])["error"].startswith("ROWS-DROPPED-WITHOUT-REASON")
