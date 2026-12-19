"""A dependent row staged by a refire sees its inherited predecessor's DONE bytes in the live tree, through `ask_stage`."""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import halt_tree_evict, row_returns
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.tests.test_refire_inherited_done_rematerialises import (
    NEW,
    OLD,
    RUN,
    _refire,
    _repo,
)

pytestmark = [pytest.mark.spawns_process]


def test_dependent_row_is_staged_over_the_predecessors_bytes_not_head(tmp_path: Path) -> None:
    repo = _repo(tmp_path, evicted=True)
    assert (repo / "pkg/C2.md").read_bytes() == OLD

    reply = _refire(repo)

    assert "error" not in reply, reply
    staged = {r["id"] for r in reply["rows"]}
    assert "C3" in staged
    assert (repo / "pkg/C2.md").read_bytes() == NEW


def test_an_independent_row_is_left_at_head(tmp_path: Path) -> None:
    repo = _repo(tmp_path, evicted=True)

    reply = _refire(repo)

    assert "error" not in reply, reply
    assert (repo / "pkg/C4.md").read_bytes() == OLD
    assert (repo / "pkg/C3.md").read_bytes() == OLD


def test_present_predecessor_bytes_are_neither_restored_nor_reopened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, evicted=False)

    def boom(*_a, **_k):
        raise AssertionError("restore called")

    monkeypatch.setattr(halt_tree_evict, "restore_for_run", boom)
    reply = _refire(repo)

    assert "error" not in reply, reply
    assert (repo / "pkg/C2.md").read_bytes() == NEW
    assert "C2" in row_returns.read(record_dir(repo, RUN))
