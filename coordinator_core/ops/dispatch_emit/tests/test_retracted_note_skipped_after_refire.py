"""A retracted revise note is retracted on every run that carries it and the revise checklist never lists it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import ask_compose, op, run_notes
from coordinator_core.ops.dispatch_emit import requirements_ledger as rl

ORIGIN = "ask-20261211T200934-2ff86d"
REFIRE = "ask-20261211T202135-9fa302"
KEPT = "keep the schema"
GONE = "capture date is applied by hand"


def _chain(repo: Path, *, carry: bool = True) -> None:
    (repo / ".git").mkdir(exist_ok=True)
    rl.start(repo, ORIGIN)
    rl.revise(repo, ORIGIN, note=GONE)
    rl.revise(repo, ORIGIN, note=KEPT)
    rl.start(repo, REFIRE)
    if carry:
        assert len(rl.carry_notes(repo, [ORIGIN], REFIRE)) == 2
    rl.start(repo, REFIRE, resumed_from=ORIGIN)


def _live_texts(repo: Path, run_id: str = REFIRE, prior: str = ORIGIN) -> list[str]:
    return [e["note"] for e in op._live_carried_notes(repo, run_id, prior)]


def _assert_gone_everywhere(repo: Path) -> None:
    carried = {e["note"]: e for e in rl.carried_notes(repo, REFIRE)}
    assert carried[GONE]["retracted"] is not None and carried[KEPT]["retracted"] is None
    assert _live_texts(repo) == [KEPT]
    assert GONE not in rl.read_notes(rl.run_dir(repo, REFIRE))
    assert len(rl.note_ids(rl.run_dir(repo, REFIRE))) == len(rl.read_notes(rl.run_dir(repo, REFIRE)))
    view = (rl.run_dir(repo, REFIRE) / rl.LEDGER_VIEW_FILE).read_text(encoding="utf-8")
    assert f"> {GONE}" not in view and "was retracted" in view and f"> {KEPT}" in view


def _checklist(repo: Path) -> str:
    return ask_compose._revise_checklist_js(op._live_carried_notes(repo, REFIRE, ORIGIN), [])


def test_retract_on_the_refire_copy_retracts_the_origin_too(tmp_path: Path) -> None:
    _chain(tmp_path)
    rl.revise(tmp_path, REFIRE, retract_note={"note_id": "N1", "reason": "applied by hand"})
    _assert_gone_everywhere(tmp_path)
    origin_notes = {e["note"]: e for e in run_notes.entries(rl.run_dir(tmp_path, ORIGIN) / rl.NOTES_FILE, ORIGIN)}
    assert origin_notes[GONE]["retracted"] is not None and origin_notes[KEPT]["retracted"] is None


def test_retract_on_the_origin_re_renders_the_refire_view(tmp_path: Path) -> None:
    _chain(tmp_path)
    view = rl.run_dir(tmp_path, REFIRE) / rl.LEDGER_VIEW_FILE
    assert f"> {GONE}" in view.read_text(encoding="utf-8")
    rl.revise(tmp_path, ORIGIN, retract_note={"note_id": "N1", "reason": "applied by hand"})
    _assert_gone_everywhere(tmp_path)


@pytest.mark.parametrize("shown", [f"{ORIGIN} N1", f"{ORIGIN}:N1"])
def test_retract_names_the_carried_note_a_refire_shows(tmp_path: Path, shown: str) -> None:
    _chain(tmp_path, carry=False)
    assert _live_texts(tmp_path) == [GONE, KEPT]
    rl.revise(tmp_path, REFIRE, retract_note={"note_id": shown, "reason": "applied by hand"})
    assert _live_texts(tmp_path) == [KEPT]
    assert GONE not in _checklist(tmp_path) and KEPT in _checklist(tmp_path)
    with pytest.raises(rl.LedgerRefused, match="already retracted"):
        rl.revise(tmp_path, REFIRE, retract_note={"note_id": shown, "reason": "again"})


def test_a_plain_id_the_refire_does_not_own_resolves_to_the_carried_note(tmp_path: Path) -> None:
    _chain(tmp_path, carry=False)
    rl.revise(tmp_path, REFIRE, retract_note={"note_id": "N2", "reason": "done"})
    assert _live_texts(tmp_path) == [GONE]
    with pytest.raises(rl.LedgerRefused, match="holds no note N3"):
        rl.revise(tmp_path, REFIRE, retract_note={"note_id": "N3", "reason": "x"})


def test_a_live_copy_under_a_retracted_origin_is_retracted(tmp_path: Path) -> None:
    _chain(tmp_path)
    notes = rl.run_dir(tmp_path, ORIGIN) / rl.NOTES_FILE
    with notes.open("ab") as fh:
        fh.write(run_notes.retraction_line("N1", "applied by hand", "2026-12-11T21:32:44Z", "em"))
    assert _live_texts(tmp_path) == [KEPT]
    assert rl.read_notes(rl.run_dir(tmp_path, REFIRE)) == [GONE, KEPT]
    rl.revise(tmp_path, REFIRE, retract_note={"note_id": "N1", "reason": "sync the copy"})
    _assert_gone_everywhere(tmp_path)


def test_a_retracted_note_is_not_on_the_checklist_and_a_live_one_still_is(tmp_path: Path) -> None:
    _chain(tmp_path)
    before = _checklist(tmp_path)
    assert GONE in before and KEPT in before
    rl.revise(tmp_path, ORIGIN, retract_note={"note_id": "N1", "reason": "applied by hand"})
    after = _checklist(tmp_path)
    assert GONE not in after and KEPT in after
    rl.revise(tmp_path, ORIGIN, retract_note={"note_id": "N2", "reason": "applied by hand"})
    assert _checklist(tmp_path) == ""


def test_handler_retract_then_refire_view_lists_no_live_note(tmp_path: Path) -> None:
    _chain(tmp_path)
    out = rl._handler({"run_id": REFIRE, "retract_note": {"note_id": "N1", "reason": "done"}}, repo_root=tmp_path)
    assert out.get("retracted_note") == {"run_id": REFIRE, "note_id": "N1"}, out
    again = rl._handler({"run_id": ORIGIN, "retract_note": {"note_id": "N1", "reason": "again"}}, repo_root=tmp_path)
    assert "already retracted" in again["error"]
    _assert_gone_everywhere(tmp_path)


def _live_in(repo: Path, run_id: str) -> list[str]:
    return [e["note"] for e in run_notes.live(rl._note_entries(rl.run_dir(repo, run_id), run_id))]


def _origin_with_note(repo: Path, origin: str = "lin-origin") -> None:
    (repo / ".git").mkdir(exist_ok=True)
    rl.start(repo, origin)
    rl.revise(repo, origin, note=GONE)


def _retract_at(repo: Path, run_id: str) -> None:
    rl.revise(repo, run_id, retract_note={"note_id": "N1", "reason": "applied by hand"})


def test_siblings_and_grandchildren_of_the_origin_are_retracted(tmp_path: Path) -> None:
    _origin_with_note(tmp_path)
    for child, parent in (("lin-a", "lin-origin"), ("lin-b", "lin-origin"), ("lin-a1", "lin-a")):
        rl.start(tmp_path, child)
        assert len(rl.carry_notes(tmp_path, [parent], child)) == 1
        rl.start(tmp_path, child, resumed_from=parent)
    _retract_at(tmp_path, "lin-a1")
    for rid in ("lin-origin", "lin-a", "lin-b", "lin-a1"):
        assert _live_in(tmp_path, rid) == [], rid


def test_a_copy_made_by_carry_notes_alone_is_retracted_from_the_origin(tmp_path: Path) -> None:
    _origin_with_note(tmp_path)
    rl.start(tmp_path, "lin-copy")
    assert len(rl.carry_notes(tmp_path, ["lin-origin"], "lin-copy")) == 1
    assert rl.read_run(rl.run_dir(tmp_path, "lin-copy")).get(rl.RESUMED_FROM_FIELD) is None
    assert "lin-copy" in rl.read_run(rl.run_dir(tmp_path, "lin-origin"))[rl.SUCCESSORS_FIELD]
    _retract_at(tmp_path, "lin-origin")
    assert _live_in(tmp_path, "lin-copy") == []


def test_carry_register_records_the_supersedes_link_as_a_successor(tmp_path: Path) -> None:
    _origin_with_note(tmp_path)
    rl.start(tmp_path, "lin-next")
    rl.carry_register(tmp_path, "lin-origin", "lin-next")
    assert rl.read_run(rl.run_dir(tmp_path, "lin-next"))[rl.SUPERSEDES_FIELD] == "lin-origin"
    assert rl.read_run(rl.run_dir(tmp_path, "lin-origin"))[rl.SUCCESSORS_FIELD] == ["lin-next"]


def test_three_chained_children_of_one_parent_are_all_reached(tmp_path: Path) -> None:
    _origin_with_note(tmp_path)
    kids = ["lin-k1", "lin-k2", "lin-k3"]
    for kid in kids:
        rl.start(tmp_path, kid, chain_parent="lin-origin")
        rl.carry_notes(tmp_path, ["lin-origin"], kid)
    parent = rl.read_run(rl.run_dir(tmp_path, "lin-origin"))
    assert parent[rl.CONTINUED_BY_FIELD] == "lin-k3" and parent[rl.SUCCESSORS_FIELD] == kids
    _retract_at(tmp_path, "lin-origin")
    assert [_live_in(tmp_path, k) for k in kids] == [[], [], []]


def test_a_chain_of_more_than_sixteen_runs_is_retracted_to_its_end(tmp_path: Path) -> None:
    _origin_with_note(tmp_path)
    chain = ["lin-origin"] + [f"lin-c{i:02d}" for i in range(20)]
    for prev, rid in zip(chain, chain[1:]):
        rl.start(tmp_path, rid)
        assert len(rl.carry_notes(tmp_path, [prev], rid)) == 1
        rl.start(tmp_path, rid, resumed_from=prev)
    assert _live_in(tmp_path, chain[-1]) == [GONE]
    _retract_at(tmp_path, "lin-origin")
    assert all(_live_in(tmp_path, rid) == [] for rid in chain)


def test_a_run_outside_the_lineage_holding_the_same_text_is_untouched_and_never_read(tmp_path: Path, monkeypatch) -> None:
    _origin_with_note(tmp_path)
    rl.start(tmp_path, "lin-child", resumed_from="lin-origin")
    rl.start(tmp_path, "lin-outside")
    shared = rl._note_entries(rl.run_dir(tmp_path, "lin-origin"), "lin-origin")[0]
    (rl.run_dir(tmp_path, "lin-outside") / rl.NOTES_FILE).write_text(
        json.dumps({"note": shared["note"], "at": shared["at"]}) + "\n", encoding="utf-8",
    )
    rl.start(tmp_path, "lin-bystander")
    read: list[str] = []
    real = rl._note_entries
    monkeypatch.setattr(rl, "_note_entries", lambda d, rid: (read.append(rid), real(d, rid))[1])
    _retract_at(tmp_path, "lin-origin")
    touched = set(read)
    assert "lin-outside" not in touched and "lin-bystander" not in touched
    assert _live_in(tmp_path, "lin-outside") == [GONE]


def test_a_successor_the_halt_marker_names_is_reached_without_a_start_link(tmp_path: Path) -> None:
    _origin_with_note(tmp_path)
    rl.start(tmp_path, "lin-halted-succ")
    assert len(rl.carry_notes(tmp_path, ["lin-origin"], "lin-halted-succ")) == 1
    origin = rl.run_dir(tmp_path, "lin-origin")
    run = rl.read_run(origin)
    run.pop(rl.SUCCESSORS_FIELD)
    rl._write_run(origin, run)
    (origin / "halted.json").write_text(json.dumps({"superseded_by": "lin-halted-succ"}), encoding="utf-8")
    _retract_at(tmp_path, "lin-origin")
    assert _live_in(tmp_path, "lin-halted-succ") == []


def test_a_lineage_run_outside_the_chain_is_refused(tmp_path: Path) -> None:
    _chain(tmp_path)
    notes = rl.run_dir(tmp_path, ORIGIN) / rl.NOTES_FILE
    before = notes.read_bytes()
    with pytest.raises(rl.LedgerRefused, match="not in the note lineage"):
        rl.revise(tmp_path, REFIRE, retract_note={"note_id": "ask-other N1", "reason": "x"})
    assert notes.read_bytes() == before
