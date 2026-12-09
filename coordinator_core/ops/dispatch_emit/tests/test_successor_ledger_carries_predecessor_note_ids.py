"""A minted successor's ledger carries the predecessor's revise notes with their original ids and the
predecessor run id, for notes added before the mint and after it."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import halted_run, halt_refire
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl
from coordinator_core.ops.dispatch_emit import run_notes

PRED = "warp-2026-12-08-x-4351f8-20261208T000000-aaaaaa"
SUCC = "warp-2026-12-08-x-4351f8-20261209T001151-bbbbbb"


def _mint(repo: Path) -> None:
    rl.start(repo, PRED)
    rl.revise(repo, PRED, note="before mint: case a")
    rl.revise(repo, PRED, note="before mint: case b")
    rl.start(repo, SUCC)
    marker = {"status": halted_run.STATUS_HALTED, "sizing_rel": None}
    (rl.run_dir(repo, PRED) / "halted.json").write_text(json.dumps(marker), encoding="utf-8")
    out = halt_refire.inherit_predecessor_state(repo, SUCC, PRED)
    assert out["ok"], out


def _view(repo: Path) -> str:
    return (rl.run_dir(repo, SUCC) / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")


def test_note_before_mint_keeps_original_id_and_predecessor_run(tmp_path: Path) -> None:
    _mint(tmp_path)
    got = {e["note"]: e for e in rl.carried_notes(tmp_path, SUCC)}
    assert got["before mint: case a"]["id"] == "N1" and got["before mint: case a"]["run"] == PRED
    assert got["before mint: case b"]["id"] == "N2" and got["before mint: case b"]["run"] == PRED


def test_note_after_mint_reaches_successor_without_reapply(tmp_path: Path) -> None:
    _mint(tmp_path)
    rl.revise(tmp_path, PRED, note="after mint: case c")
    got = {e["note"]: e for e in rl.carried_notes(tmp_path, SUCC)}
    assert got["after mint: case c"]["id"] == "N3" and got["after mint: case c"]["run"] == PRED
    view = _view(tmp_path)
    assert f"{PRED} N3 at" in view and "after mint: case c" in view
    assert f"{PRED} N1 at" in view


def test_note_after_mint_without_a_marker_still_reads_live(tmp_path: Path) -> None:
    rl.start(tmp_path, PRED)
    rl.start(tmp_path, SUCC)
    run = rl.read_run(rl.run_dir(tmp_path, SUCC))
    rl._write_run(rl.run_dir(tmp_path, SUCC), {**run, rl.PREDECESSOR_FIELD: PRED})
    rl.revise(tmp_path, PRED, note="late")
    assert [(e["run"], e["id"]) for e in rl.carried_notes(tmp_path, SUCC)] == [(PRED, "N1")]


def test_unlinked_run_does_not_read_a_stranger_notes(tmp_path: Path) -> None:
    rl.start(tmp_path, PRED)
    rl.start(tmp_path, SUCC)
    rl.revise(tmp_path, PRED, note="private")
    assert rl.carried_notes(tmp_path, SUCC) == []


def test_carry_notes_writes_origin_fields_and_view_prints_them(tmp_path: Path) -> None:
    rl.start(tmp_path, PRED)
    rl.revise(tmp_path, PRED, note="first")
    rl.revise(tmp_path, PRED, note="second")
    rl.start(tmp_path, SUCC)
    moved = rl.carry_notes(tmp_path, [PRED], SUCC)
    assert [(m["origin_run"], m["origin_id"]) for m in moved] == [(PRED, "N1"), (PRED, "N2")]
    own = run_notes.entries(rl.run_dir(tmp_path, SUCC) / rl.NOTES_FILE, SUCC)
    assert [(e["id"], e["origin_run"], e["origin_id"]) for e in own] == [("N1", PRED, "N1"), ("N2", PRED, "N2")]
    assert f"{SUCC} N2 (from {PRED} N2) at" in _view(tmp_path)


def test_origin_survives_a_second_hop(tmp_path: Path) -> None:
    third = "warp-2026-12-08-x-4351f8-20261209T002000-cccccc"
    rl.start(tmp_path, PRED)
    rl.revise(tmp_path, PRED, note="a")
    rl.revise(tmp_path, PRED, note="b")
    rl.start(tmp_path, SUCC)
    rl.carry_notes(tmp_path, [PRED], SUCC)
    rl.start(tmp_path, third)
    moved = rl.carry_notes(tmp_path, [SUCC], third)
    assert [(m["origin_run"], m["origin_id"]) for m in moved] == [(PRED, "N1"), (PRED, "N2")]


def test_entries_without_origin_render_the_plain_line(tmp_path: Path) -> None:
    rl.start(tmp_path, PRED)
    rl.revise(tmp_path, PRED, note="plain")
    lines = run_notes.render_section(run_notes.entries(rl.run_dir(tmp_path, PRED) / rl.NOTES_FILE, PRED))
    assert any(ln.startswith(f"{PRED} N1 at ") for ln in lines)
    assert not any("(from " in ln for ln in lines)


def test_predecessor_link_survives_a_start_rewrite(tmp_path: Path) -> None:
    _mint(tmp_path)
    rl.start(tmp_path, SUCC)
    assert rl.read_run(rl.run_dir(tmp_path, SUCC))[rl.PREDECESSOR_FIELD] == PRED
