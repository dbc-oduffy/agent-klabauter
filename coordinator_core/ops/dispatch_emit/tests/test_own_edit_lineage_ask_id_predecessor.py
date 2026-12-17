"""A successor whose predecessor is an `ask-` id (never a warp run) reads the own-edit journal of the staged run bound
to the same sizing, and never a run of another sizing."""

from __future__ import annotations

import json
from pathlib import Path

from coordinator_core.ops.dispatch_emit import own_edit_journal as j
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

ASK = "ask-20261210T111414-39a780"
STAGED = "warp-2026-12-10-land-path-fixture-39a780-20261210T112000-1dfc33"
SUCC = "warp-2026-12-10-land-path-fixture-39a780-20261211T020000-cf0260"
OTHER = "warp-2026-12-10-unrelated-sizing-bbbbbb-20261210T112500-9abcde"
SIZING = "state/sizings/2026-12/2026-12-10-land-path-fixture-39a780.yaml"
OTHER_SIZING = "state/sizings/2026-12/2026-12-10-unrelated-sizing-bbbbbb.yaml"
EDITED = "pkg/edited.py"


def _run(root: Path, run_id: str, **fields) -> Path:
    rec = record_dir(root, run_id)
    rec.mkdir(parents=True, exist_ok=True)
    (rec / "run.json").write_text(json.dumps({"run_id": run_id, **fields}), encoding="utf-8")
    return rec


def _world(root: Path) -> Path:
    _run(root, ASK, sizing_rel=SIZING)
    staged = _run(root, STAGED, sizing_rel=SIZING)
    j.append(staged, EDITED, "edit", "a = 1", "a = 2")
    other = _run(root, OTHER, sizing_rel=OTHER_SIZING)
    j.append(other, "pkg/other.py", "edit", "x", "y")
    return _run(root, SUCC, sizing_rel=SIZING, predecessor=ASK)


def test_an_ask_id_predecessor_resolves_to_the_staged_run_bound_to_the_same_sizing(tmp_path):
    succ = _world(tmp_path)

    got = j.entries(succ)

    assert [(e["old"], e["new"]) for e in got[EDITED]] == [("a = 1", "a = 2")]
    assert j.has_journal(succ)


def test_a_run_of_another_sizing_is_never_read(tmp_path):
    succ = _world(tmp_path)

    assert "pkg/other.py" not in j.entries(succ)


def test_the_predecessor_edits_precede_the_successors_own_in_replay_order(tmp_path):
    succ = _world(tmp_path)
    j.append(succ, EDITED, "edit", "a = 2", "a = 3")

    got = j.entries(succ)[EDITED]

    assert [(e["old"], e["new"]) for e in got] == [("a = 1", "a = 2"), ("a = 2", "a = 3")]
    assert j.replay(b"a = 1\n", got) == b"a = 3\n"


def test_a_successor_with_no_predecessor_link_reads_the_same_sizing_journals(tmp_path):
    _world(tmp_path)
    lone = _run(tmp_path, "warp-2026-12-10-land-path-fixture-39a780-20261211T030000-aaaaaa", sizing_rel=SIZING)

    got = j.entries(lone)

    assert list(got) == [EDITED] and j.has_journal(lone)


def test_a_successor_of_another_sizing_with_no_link_reads_only_its_own_journal(tmp_path):
    _world(tmp_path)
    lone = _run(
        tmp_path,
        "warp-2026-12-10-third-sizing-cccccc-20261211T030000-aaaaaa",
        sizing_rel="state/sizings/2026-12/2026-12-10-third-sizing-cccccc.yaml",
    )

    assert j.entries(lone) == {} and not j.has_journal(lone)


def test_an_ask_predecessor_and_the_staged_run_of_the_same_sizing_are_both_read_oldest_first(tmp_path):
    ask = _run(tmp_path, ASK, sizing_rel=SIZING)
    j.append(ask, EDITED, "edit", "b = 1", "b = 2")
    staged = _run(tmp_path, STAGED, sizing_rel=SIZING)
    j.append(staged, "pkg/staged_only.py", "edit", "s", "t")
    succ = _run(tmp_path, SUCC, sizing_rel=SIZING, predecessor=ASK)

    got = j.entries(succ)

    assert list(got) == [EDITED, "pkg/staged_only.py"]
