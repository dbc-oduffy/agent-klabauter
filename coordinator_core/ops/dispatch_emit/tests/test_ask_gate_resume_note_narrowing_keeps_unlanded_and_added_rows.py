"""An EM note naming one row never drops finished-unlanded rows or rows added since the halt from a resume."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import ask_gate, halted_run, kept_work, resume_snapshot
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate import REL, _put, repo  # noqa: F401
from coordinator_core.ops.dispatch_emit.tests.test_ask_gate_resume import PLAN_REL, _plan
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage import read_stage_reply

pytestmark = pytest.mark.complete

RUN = "ask-20261001T000000-aaaaaa"
NOTE = "C6 gaps to close on resume: repoint some/C2.py to the new field model; add a render_line."


@pytest.fixture(autouse=True)
def _no_bind(monkeypatch):
    monkeypatch.setattr(ask_gate, "_bind_run", lambda *a, **k: None)


def _halted_run(repo):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _plan(repo, rows=[(f"C{n}", "open") for n in range(1, 8)])
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="commit", sizing_rel=REL, plan_rel=PLAN_REL)
    owner, withheld = {}, {}
    for n in range(1, 6):
        path = repo / "some" / f"C{n}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"print({n})\n".encode())
        owner[f"some/C{n}.py"] = f"C{n}"
        withheld[f"some/C{n}.py"] = "halt-record-only"
    kept_work.write(record, kept_work.kept_chunks(repo, owner, withheld), None)
    (record / "manifest.json").write_text(
        json.dumps({"rows": [{"id": f"C{n}"} for n in (1, 2, 3, 4, 5, 6)]}), encoding="utf-8",
    )
    (record / "notes.jsonl").write_text(json.dumps({"note": NOTE, "at": "t"}) + "\n", encoding="utf-8")
    return record


def test_note_naming_one_row_keeps_unlanded_and_added_rows_in_the_resume(repo):  # noqa: F811
    _halted_run(repo)
    sink: list = []
    verdict = ask_gate.gate(repo, REL, run_id=RUN, kept_sink=sink)
    assert verdict.halt is None, verdict.halt
    assert verdict.resume_rows == ["C1", "C2", "C3", "C4", "C5", "C6", "C7"]
    assert sink and set(sink[0][0]) == {"C1", "C3", "C4", "C5"} and sink[0][1] == RUN


def test_snapshot_never_leaves_an_open_row_unreasoned_and_the_refire_stages(repo):  # noqa: F811
    _halted_run(repo)
    reply = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo / ".git")
    assert reply["halt"] is None, reply
    snap = resume_snapshot.read(repo, RUN, PLAN_REL)
    assert {"C2", "C6", "C7"} <= snap.resume_rows
    assert snap.kept == frozenset({"C1", "C3", "C4", "C5"})
    staged = read_stage_reply(repo, {"manifest_handle": reply["manifest_handle"]})
    assert "error" not in staged, staged
    assert {"C2", "C6", "C7"} <= {r["id"] for r in staged["rows"]}


_STAGED_5B9323 = ["C0", "C1", "C2", "C4", "C6", "C10", "scope-1"]
_NOTES_5B9323 = ("J2: C9 is discharged.", "EM ruling on C6 BLOCKED; C4 stays as written.")


def _halted_5b9323(repo):  # noqa: F811
    _put(repo, tshirt="S", route="spec-dispatch")
    _plan(repo, rows=[(r, "open") for r in _STAGED_5B9323])
    record = repo / RECORD_DIR_ROOT / RUN
    halted_run.write_halt_marker(record, halted="commit", sizing_rel=REL, plan_rel=PLAN_REL)
    (record / "manifest.json").write_text(
        json.dumps({"rows": [{"id": r} for r in _STAGED_5B9323]}), encoding="utf-8",
    )
    (record / "notes.jsonl").write_text(
        "".join(json.dumps({"note": n, "at": "t"}) + "\n" for n in _NOTES_5B9323), encoding="utf-8",
    )


def test_notes_naming_some_staged_rows_never_drop_the_rest_of_the_resume(repo):  # noqa: F811
    _halted_5b9323(repo)
    verdict = ask_gate.gate(repo, REL, run_id=RUN)
    assert verdict.halt is None, verdict.halt
    assert verdict.resume_rows == _STAGED_5B9323


def test_refire_after_notes_stages_every_staged_row_without_a_drop_refusal(repo):  # noqa: F811
    _halted_5b9323(repo)
    reply = ask_gate._handler({"sizing_path": REL, "run_id": RUN}, repo_root=repo / ".git")
    assert reply["halt"] is None, reply
    staged = read_stage_reply(repo, {"manifest_handle": reply["manifest_handle"]})
    assert "ROWS-DROPPED-WITHOUT-REASON" not in json.dumps(staged), staged
    assert {"C0", "C1", "C2", "C10", "scope-1"} <= {r["id"] for r in staged["rows"]}
