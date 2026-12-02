"""`pending_oracle.spool_refire` writes nothing, and charges no refire budget, for the group-em home.

The group-em home reaches it through the unlanded-ask resubmitter: `stranded_wait.on_idle_tick` hands
`_roster(served)` (served repos plus the recorded `unlanded-repos.json` roster) to `_unlanded_pass`, which
ticks `unlanded_ask.tick` per roster entry; a recorded group-em home rooted there makes `unlanded_ask._tick`
(refire pass) and `unlanded_ask._resume_cleared` (cause-cleared pass) call `spool_refire(main, ..., queued=True)`
with the home as root.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit import pending_oracle, refire_budget

SIZING = "state/warp/ask-x/sizing.md"
RUN = "ask-20261110T203935-d860f8"


@pytest.fixture
def homes(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    registry = tmp_path / "registry"
    settings.mkdir()
    registry.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("MACHINE_LOCAL_REGISTRY_DIR", str(registry))
    monkeypatch.delenv("MACHINE_LOCAL_COORDINATOR_GROUP_EM_HOME", raising=False)
    monkeypatch.delenv("MACHINE_LOCAL_COORDINATOR_GENERAL_WORK_HOME", raising=False)
    gem = gem_home.resolve_home()
    (gem / ".git").mkdir(parents=True)
    (tmp_path / "engine-repo" / ".git").mkdir(parents=True)
    return gem, tmp_path / "engine-repo"


def _spool_files(root: Path) -> list:
    spool = root / ".coordinator-local" / "ask-spool"
    return sorted(p for p in spool.rglob("*") if p.is_file()) if spool.exists() else []


def test_the_group_em_home_is_refused_with_no_entry_and_no_budget_charge(homes):
    gem, _ = homes
    assert pending_oracle.spool_refire(gem, RUN, SIZING, 1) is False
    assert _spool_files(gem) == []
    assert refire_budget.spent(gem, SIZING) is False
    assert refire_budget.charge(gem, SIZING) is True


def test_the_group_em_home_is_refused_on_the_queued_resubmitter_path(homes):
    gem, _ = homes
    assert pending_oracle.spool_refire(gem, RUN, SIZING, 1, source="unlanded-ask", queued=True) is False
    assert _spool_files(gem) == []


def test_an_engine_repo_root_still_spools_an_entry(homes):
    _, repo = homes
    assert pending_oracle.spool_refire(repo, RUN, SIZING, 1) is True
    assert len(_spool_files(repo)) >= 1
