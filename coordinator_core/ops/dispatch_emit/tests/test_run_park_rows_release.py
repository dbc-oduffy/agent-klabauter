"""`park_rows` with `release: true` un-parks a row: Example-Game-Repo 3c561b parked C7, which held its write-overlap dependent
C5 (the joint source+bundle row) out of the recompose, and no revise could undo the park."""

from __future__ import annotations

import json

import pytest

from coordinator_core.ops.dispatch_emit import run_park_rows


def test_a_release_line_drops_the_parked_row(tmp_path):
    run_park_rows.record(tmp_path, run_park_rows.validate([{"row": "C7", "reason": "owed live witness"},
                                                          {"row": "C8", "reason": "post-landing"}]), "t1")
    assert set(run_park_rows.read([tmp_path])) == {"C7", "C8"}

    run_park_rows.record(tmp_path, run_park_rows.validate([{"row": "C7", "reason": "accept partial instead", "release": True}]), "t2")

    assert run_park_rows.read([tmp_path]) == {"C8": "post-landing"}
    last = (tmp_path / run_park_rows.PARKED_ROWS_FILE).read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(last)["released"] is True


def test_a_release_in_a_later_run_of_the_chain_wins_and_a_repark_parks_again(tmp_path):
    older, newer = tmp_path / "a", tmp_path / "b"
    run_park_rows.record(older, run_park_rows.validate([{"row": "C7", "reason": "owed"}]), "t1")
    run_park_rows.record(newer, run_park_rows.validate([{"row": "C7", "reason": "released", "release": True}]), "t2")
    assert run_park_rows.read([older, newer]) == {}
    run_park_rows.record(newer, run_park_rows.validate([{"row": "C7", "reason": "parked again"}]), "t3")
    assert run_park_rows.read([older, newer]) == {"C7": "parked again"}


def test_release_must_be_a_bool(tmp_path):
    with pytest.raises(ValueError, match="release"):
        run_park_rows.validate([{"row": "C7", "reason": "x", "release": "yes"}])
