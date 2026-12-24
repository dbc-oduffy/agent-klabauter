"""The catalog-entry landing replay, in process: lineage-withholds and own-catalog-image reach the
review, checkpoint and landing ops, and switching either off turns its flag false."""

from __future__ import annotations

import json

import pytest

from coordinator_core.benchmarks import catalog_entry_landing_replay as replay
from coordinator_core.contract import catalog_entry_split
from coordinator_core.ops.dispatch_emit import run_withhold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir

pytestmark = [pytest.mark.spawns_process, pytest.mark.cadence]


def _run(capsys) -> tuple:
    code = replay.main(["--in-process"])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_both_outcomes_hold_through_the_real_ops(capsys) -> None:
    code, out = _run(capsys)

    assert code == 0, out
    assert out["ok"] is True and out["withheld_absent"] is True and out["own_entries_only"] is True, out
    assert len(out["commits"]) == 5, out


def test_without_lineage_withholds_the_replay_reports_the_withheld_path(capsys, monkeypatch) -> None:
    monkeypatch.setattr(run_withhold, "lineage_dirs", lambda root, run_id: [record_dir(root, run_id)])

    code, out = _run(capsys)

    assert code == 1 and out["withheld_absent"] is False, out
    assert out["own_entries_only"] is True, out


def test_without_the_own_catalog_image_the_replay_reports_peer_entries(capsys, monkeypatch) -> None:
    monkeypatch.setattr(
        catalog_entry_split, "own_image",
        lambda root, run_id, path, head, tree, **kw: {"bytes": tree[path], "excluded": []},
    )

    code, out = _run(capsys)

    assert code == 1 and out["own_entries_only"] is False, out
    assert out["withheld_absent"] is True, out
