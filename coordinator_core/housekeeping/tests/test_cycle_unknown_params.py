"""`housekeeping.cycle` refuses a param it does not read before anything runs."""

from __future__ import annotations

import pytest

from coordinator_core.housekeeping import cycle
from coordinator_core.ops import handoff_archive_transition


@pytest.mark.parametrize("extra", [{"dry_run": True}, {"dry_run": False}, {"mode": "chain"}, {"__probe": 1}])
def test_unknown_param_is_refused_before_anything_runs(tmp_path, monkeypatch, extra):
    def _never(*args, **kwargs):
        raise AssertionError("a leg was reached")

    monkeypatch.setattr(cycle, "run", _never)
    monkeypatch.setattr(handoff_archive_transition, "_handler", _never)

    result = cycle._handler(
        {**extra, "transition": {"handoff_path": "state/handoffs/x.md"}}, tmp_path / ".git"
    )

    assert result["exit_code"] == 1
    assert next(iter(extra)) in result["error"]
    assert "nothing ran" in result["error"]


def test_every_accepted_param_still_reaches_the_sweep(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(cycle, "main_worktree_root", lambda common_dir: tmp_path)
    monkeypatch.setattr(
        cycle, "run", lambda root, cap, **kwargs: seen.update(cap=cap, **kwargs) or {}
    )

    result = cycle._handler({"cap": 3, "close": False}, tmp_path / ".git")

    assert result["exit_code"] == 0
    assert (seen["cap"], seen["close"]) == (3, False)
