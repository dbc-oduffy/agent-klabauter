"""E2E: a waiter parked behind a live, stale-stamped holder is named by the status op and not started."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from coordinator_core import ipc, warp_live
from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import blocker_check, run_token, stage_wait, stranded_wait
from coordinator_core.ops.dispatch_emit.tests import parked_overlap_seed as drill

pytestmark = pytest.mark.complete


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    monkeypatch.setattr(warp_live, "_owner_exited", lambda session, minted: False)
    blocker_check._VERDICTS.clear()
    return root


def _status(root: Path) -> dict:
    reply = asyncio.run(ipc.dispatch_message({
        "jsonrpc": "2.0", "id": 1, "method": "dispatch.stage_wait_status",
        "params": {"run_id": drill.WAITER}, "_origin_worktree": str(root),
    }))
    assert "result" in reply, reply
    return reply["result"]


def _assert_held(reply: dict) -> None:
    assert reply["status"] == "waiting", reply
    assert reply["blockers"] == [{"kind": "run_end", "ref": drill.HOLDER, "state": "live", "paths": ["a.py"]}]
    assert "start_call" not in reply
    assert drill.HOLDER in reply["park_reason"]


def test_a_woken_waiter_names_its_live_holder_until_the_holder_ends(repo) -> None:
    drill.seed(repo, holder_age_s=609)

    _assert_held(_status(repo))

    drill.end_holder(repo)
    reply = _status(repo)

    assert [b for b in reply["blockers"] if b["state"] == "live"] == []
    assert reply["park_reason"]
    assert "start_call" in reply


@pytest.mark.parametrize("sweep", [run_token.sweep_terminal_waiters, stranded_wait.sweep])
def test_a_sweep_starts_nothing_behind_a_stale_stamped_holder(repo, sweep) -> None:
    drill.seed(repo, observed=False, holder_age_s=609)

    assert sweep(repo) == []

    assert stage_wait.read(repo, drill.WAITER)["started"] is False
    assert spool.list_pending(str(repo)) == []
    _assert_held(_status(repo))

    drill.end_holder(repo)
    sweep(repo)

    assert stage_wait.read(repo, drill.WAITER)["started"] is True
    assert len(spool.list_pending(str(repo))) == 1


def test_the_seed_clean_refuses_a_directory_it_did_not_create(repo) -> None:
    with pytest.raises(SystemExit):
        drill.clean(repo)

    assert repo.is_dir()
