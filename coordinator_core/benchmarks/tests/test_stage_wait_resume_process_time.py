"""Pins one `stage_wait.resume_halted_holders` pass over 200 wait records inside the DR-344 process-time bar."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token, stage_wait
from coordinator_core.ops.dispatch_emit.tests._git_fixture import write_checkout_head
from coordinator_core.session import harness_registry

pytestmark = pytest.mark.complete

#: The brightline process-time bar (CLAUDE.md § The brightline); DR-344.
BAR_S = 0.5
WAITS = 200
STARTED = 160
#: CPU one stubbed host-registry snapshot costs, standing for the real 8416-row psutil walk.
SNAPSHOT_COST_S = 0.1


def _spin(seconds: float) -> None:
    end = time.process_time() + seconds
    while time.process_time() < end:
        pass


@pytest.fixture
def corpus(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    write_checkout_head(root)
    for i in range(WAITS):
        stage_wait.park(root, f"waiter-{i:03d}", [f"holder-{i:03d}"], [f"src/f{i}.py"], session_id=f"s{i}")
    for i in range(STARTED):
        path = stage_wait._path(root, f"waiter-{i:03d}")
        record = stage_wait.read(root, path.stem)
        record["started"] = True
        stage_wait._write(path, record)
    snapshots = []

    def snapshot(*args, **kwargs):
        snapshots.append(1)
        _spin(SNAPSHOT_COST_S)
        return {}

    monkeypatch.setattr(harness_registry, "snapshot", snapshot)
    monkeypatch.setattr(run_token, "is_live", lambda r, owner: True)
    monkeypatch.setattr(run_token, "_read_rec", lambda r, owner, *a, **k: {"session_id": f"sess-{owner}"})
    stage_wait._SETTLED.clear()
    yield root, snapshots
    stage_wait._SETTLED.clear()


def _pass_process_s(root: Path) -> float:
    start = time.process_time()
    stage_wait.resume_halted_holders(root)
    return time.process_time() - start


def test_cold_pass_over_200_waits_is_within_the_bar_with_one_registry_snapshot(corpus):
    root, snapshots = corpus
    elapsed = _pass_process_s(root)
    assert len(snapshots) <= 1
    assert elapsed < BAR_S, f"one resume pass over {WAITS} waits took {elapsed:.3f}s process time (bar {BAR_S}s)"


def test_warm_pass_skips_started_waits_without_a_full_read(corpus, monkeypatch):
    root, snapshots = corpus
    stage_wait.resume_halted_holders(root)
    snapshots.clear()
    reads = []
    real_read = stage_wait.read
    monkeypatch.setattr(stage_wait, "read", lambda r, run_id: (reads.append(run_id), real_read(r, run_id))[1])
    elapsed = _pass_process_s(root)
    assert not [r for r in reads if int(r.rsplit("-", 1)[1]) < STARTED]
    assert len(snapshots) <= 1
    assert elapsed < BAR_S, f"warm resume pass took {elapsed:.3f}s process time (bar {BAR_S}s)"


def test_settled_cache_evicts_at_the_cap_and_still_skips_a_rewritten_settled_wait(corpus, monkeypatch):
    root, _ = corpus
    monkeypatch.setattr(stage_wait, "_SETTLED_MAX", 3)
    paths = [stage_wait._path(root, f"waiter-{i:03d}") for i in range(STARTED)]
    for path in paths:
        assert stage_wait._settled(path) is True
    assert len(stage_wait._SETTLED) <= 3
    unsettled = stage_wait._path(root, f"waiter-{STARTED:03d}")
    assert stage_wait._settled(unsettled) is False
    assert unsettled not in stage_wait._SETTLED
