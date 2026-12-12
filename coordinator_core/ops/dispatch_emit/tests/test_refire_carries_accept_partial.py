"""run_lineage.carry_over copies a predecessor's accept_partial rulings and live notes onto its successor."""

from __future__ import annotations

import json

from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_accept_partial, run_lineage, run_notes
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

A = "warp-2026-12-11-sizing-20261211T100000-aaaaaa"
B = "warp-2026-12-11-sizing-20261211T110000-bbbbbb"
LIVE = "rule: C2 accepted"
GONE = "obsolete note"


def _seed(tmp_path):
    for rid in (A, B):
        record_dir(tmp_path, rid).mkdir(parents=True)
    notes = record_dir(tmp_path, A) / rl.NOTES_FILE
    lines = [
        json.dumps({"note": LIVE, "at": "2026-12-11T10:00:00Z"}),
        json.dumps({"note": GONE, "at": "2026-12-11T10:01:00Z"}),
    ]
    notes.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with notes.open("ab") as fh:
        fh.write(run_notes.retraction_line("N2", "applied", "2026-12-11T10:02:00Z", "em"))
    run_accept_partial.record(record_dir(tmp_path, A), [{"chunk": "X", "reason": "good enough"}], "2026-12-11T10:03:00Z")


def test_carry_over_copies_rulings_and_only_live_notes(tmp_path):
    _seed(tmp_path)
    out = run_lineage.carry_over(tmp_path, A, B)
    assert out["carried"] is True
    assert "accept_partial:X" in out["copied"]
    assert run_accept_partial.read([record_dir(tmp_path, B)]) == {"X": "good enough"}
    assert {e["note"] for e in run_notes.live(rl.carried_notes(tmp_path, B))} == {LIVE}
    assert GONE not in {e["note"] for e in run_notes.live(rl.carried_notes(tmp_path, B))}


def test_second_carry_copies_nothing(tmp_path):
    _seed(tmp_path)
    run_lineage.carry_over(tmp_path, A, B)
    again = run_lineage.carry_over(tmp_path, A, B)
    assert not any(c.startswith("accept_partial:") for c in again["copied"])
    assert run_accept_partial.carry(tmp_path, A, B) == []
    lines = (record_dir(tmp_path, B) / run_accept_partial.ACCEPT_PARTIAL_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1


def test_carry_skips_a_chunk_the_successor_already_holds(tmp_path):
    _seed(tmp_path)
    run_accept_partial.record(record_dir(tmp_path, B), [{"chunk": "X", "reason": "own"}], "2026-12-11T11:00:00Z")
    assert run_accept_partial.carry(tmp_path, A, B) == []
    assert run_accept_partial.read([record_dir(tmp_path, B)]) == {"X": "own"}
