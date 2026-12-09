"""Interfaces for per-row drop reasons: snapshot reasons, drop note lines, StageManifest.dropped_rows."""

import json

from coordinator_core.ops.dispatch_emit import resume_snapshot, run_notes
from coordinator_core.ops.dispatch_emit.ask_contract import (
    ROWS_DROPPED_WITHOUT_REASON,
    ResumePlan,
    StageManifest,
)
from pathlib import Path


def test_reasons_round_trip(tmp_path: Path) -> None:
    resume_snapshot.write(tmp_path, "r1", "p.md", ["B", "A"], ["C"], reasons={"B": "landed", "A": "closed"})
    snap = resume_snapshot.read(tmp_path, "r1", "p.md")
    assert dict(snap.reasons) == {"A": "closed", "B": "landed"}
    raw = json.loads((tmp_path / "scratch/warp/r1/resume-snapshot.json").read_text(encoding="utf-8"))
    assert list(raw["reasons"]) == ["A", "B"]


def test_absent_reasons_read_empty(tmp_path: Path) -> None:
    resume_snapshot.write(tmp_path, "r1", "p.md", ["A"], [])
    raw = json.loads((tmp_path / "scratch/warp/r1/resume-snapshot.json").read_text(encoding="utf-8"))
    assert "reasons" not in raw
    assert dict(resume_snapshot.read(tmp_path, "r1", "p.md").reasons) == {}


def test_non_str_entries_dropped_and_malformed_reads_empty(tmp_path: Path) -> None:
    resume_snapshot.write(tmp_path, "r1", "p.md", ["A"], [])
    path = tmp_path / "scratch/warp/r1/resume-snapshot.json"
    body = json.loads(path.read_text(encoding="utf-8"))
    body["reasons"] = {"A": "ok", "B": 3}
    path.write_text(json.dumps(body), encoding="utf-8")
    assert dict(resume_snapshot.read(tmp_path, "r1", "p.md").reasons) == {"A": "ok"}
    body["reasons"] = ["x"]
    path.write_text(json.dumps(body), encoding="utf-8")
    assert dict(resume_snapshot.read(tmp_path, "r1", "p.md").reasons) == {}


def test_drop_lines_are_not_notes(tmp_path: Path) -> None:
    p = tmp_path / "notes.jsonl"
    n1 = (json.dumps({"note": "one", "at": "t"}) + "\n").encode()
    n2 = (json.dumps({"note": "two", "at": "t"}) + "\n").encode()
    p.write_bytes(n1 + run_notes.drop_line("FA", "x" * 900, "t", "r1") + n2)
    assert [e["id"] for e in run_notes.entries(p, "r1")] == ["N1", "N2"]
    drops = run_notes.drop_entries(p)
    assert [d["id"] for d in drops] == ["FA"]
    assert len(drops[0]["reason"]) == run_notes.REASON_CAP
    assert run_notes.drop_entries(tmp_path / "missing") == []


def test_manifest_dropped_rows_round_trip() -> None:
    base = dict(run_dir="d", rows=(), review_declared_paths=(), marker_path="m")
    assert "dropped_rows" not in StageManifest(**base).to_json()
    m = StageManifest(**base, dropped_rows=({"id": "FA", "reason": "r"},))
    assert StageManifest.from_json(m.to_json()).dropped_rows == ({"id": "FA", "reason": "r"},)


def test_names_and_defaults() -> None:
    assert ROWS_DROPPED_WITHOUT_REASON == "ROWS-DROPPED-WITHOUT-REASON"
    assert ResumePlan("p", ("A",)).not_run_reasons == ()


_PLAN_REL = "docs/plans/p.md"
_SIZING_REL = "state/sizings/2026-12/2026-12-08-s-aaaaaa.yaml"
_RUN = "warp-2026-12-08-s-aaaaaa-20261208T100000-abcdef"
_PLAN = """---
title: p
---

# p

## Tasks

```yaml plan-tasks
- id: A
  title: a
  change_kind: code-edit
  surface: a.py
  writes: [a.py]
- id: B
  title: b
  change_kind: code-edit
  surface: b.py
  writes: [b.py]
- id: D
  title: d
  change_kind: code-edit
  surface: d.py
  disposition: coded
  writes: [d.py]
- id: H
  title: h
  change_kind: code-edit
  surface: h.py
  writes: [h.py]
```
"""


def _snapshot_after(tmp_path: Path, order: list, resume: list, *, reasons=(), held=(), ledger=None):
    from coordinator_core.ops.dispatch_emit import ask_gate, run_order
    from coordinator_core.ops.dispatch_emit.ask_contract import GateVerdict, record_dir

    (tmp_path / "docs/plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / _PLAN_REL).write_text(_PLAN, encoding="utf-8", newline="\n")
    if order:
        run_order.record(record_dir(tmp_path, _RUN), order, "2026-12-08T10:00:00Z")
    verdict = GateVerdict(
        arm="S", halt=None, resume_plan=None if ledger else _PLAN_REL, resume_rows=None if ledger else resume,
        resume_ledger=ledger,
    )
    promoted = ask_gate._record_resume_snapshot(
        tmp_path, _RUN, verdict, held=held, reasons=reasons, sizing_rel=_SIZING_REL
    )
    return promoted, resume_snapshot.read(tmp_path, _RUN, _PLAN_REL)


def test_ordered_unreasoned_row_moves_to_resume_rows(tmp_path: Path) -> None:
    promoted, snap = _snapshot_after(tmp_path, ["B"], ["A"], reasons=[("D", "landed")])
    assert promoted == ["B"]
    assert "B" in snap.resume_rows and "B" not in snap.not_to_run
    assert "H" in snap.not_to_run


def test_unordered_row_is_not_promoted(tmp_path: Path) -> None:
    promoted, snap = _snapshot_after(tmp_path, [], ["A"])
    assert promoted == []
    assert "B" in snap.not_to_run


def test_ordered_row_with_a_reason_stays_not_to_run(tmp_path: Path) -> None:
    promoted, snap = _snapshot_after(tmp_path, ["B"], ["A"], reasons=[("B", "credited")])
    assert promoted == []
    assert "B" in snap.not_to_run and dict(snap.reasons)["B"] == "credited"


def test_ordered_held_and_closed_rows_stay_not_to_run(tmp_path: Path) -> None:
    promoted, snap = _snapshot_after(tmp_path, ["H", "D"], ["A"], held=[("H", "waits")])
    assert promoted == []
    assert {"H", "D"} <= set(snap.not_to_run)


def test_ledger_resume_promotes_too(tmp_path: Path) -> None:
    promoted, snap = _snapshot_after(tmp_path, ["B"], [], ledger={"plan": _PLAN_REL, "unlanded": ["A"]})
    assert promoted == ["B"]
    assert "B" in snap.resume_rows


def _unnarrowable(tmp_path: Path, *, halted: bool) -> list:
    from types import SimpleNamespace

    from coordinator_core.ops.dispatch_emit import ask_gate, halted_run
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

    run = "ask-20261001T000000-aaaaaa"
    record = record_dir(tmp_path, run)
    record.mkdir(parents=True)
    if halted:
        halted_run.write_halt_marker(record, halted="commit", sizing_rel="s.json", plan_rel="p.md")
    resume = SimpleNamespace(incomplete=("C1", "C2", "C3"), kept=(), kept_run=None)
    return ask_gate._unnarrowable_rows(tmp_path, run, resume, {"C1"})


def test_halted_run_with_no_manifest_keeps_every_unsettled_row(tmp_path: Path) -> None:
    assert _unnarrowable(tmp_path, halted=True) == ["C2", "C3"]


def test_unhalted_run_with_no_manifest_keeps_no_unproven_row(tmp_path: Path) -> None:
    assert _unnarrowable(tmp_path, halted=False) == []
