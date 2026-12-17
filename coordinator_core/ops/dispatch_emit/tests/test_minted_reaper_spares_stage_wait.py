"""A minted run parked stage-wait on a live overlap is spared by the minted reaper; an expired or started record is not."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from coordinator_core.ops import warp_run_deliverable as wrd
from coordinator_core.ops.dispatch_emit import stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir, write_run_stage_at
from coordinator_core.session import core as session_core

SELF = "5e1f0000-0000-4000-8000-0000000000a1"
PEER = "5e1f0000-0000-4000-8000-0000000000b2"
RUN = "ask-20261216T100000-aa11bb"
BLOCKER = "ask-20261216T090000-cc22dd"
HOUR = 3600.0


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").mkdir()
    monkeypatch.setenv("COORDINATOR_SESSION_ID", SELF)
    for name in ("CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDE_PID"):
        monkeypatch.delenv(name, raising=False)
    session_core.init(SELF, cwd=str(root))
    session_core.init(PEER, cwd=str(root))
    d = record_dir(root, RUN)
    d.mkdir(parents=True)
    (d / "run.json").write_text(json.dumps({"sizing_rel": "state/sizings/x.yaml"}), encoding="utf-8")
    stamp = datetime.fromtimestamp(time.time() - 2 * HOUR, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_run_stage_at(d, "minted", now=stamp)
    old = time.time() - 2 * HOUR
    for entry in (*d.iterdir(), d):
        os.utime(entry, (old, old))
    return root


def _park(root: Path, parked_ago: float) -> None:
    record = stage_wait.park(root, RUN, [BLOCKER], ["src/a.py"], now=time.time() - parked_ago)
    assert record is not None


def test_parked_unexpired_minted_run_is_not_stale(repo: Path) -> None:
    _park(repo, 60.0)
    assert wrd._stale_at_minted(repo, RUN) is False


def test_expired_parked_minted_run_is_stale(repo: Path) -> None:
    _park(repo, stage_wait.STAGE_WAIT_DEADLINE_S + 60.0)
    assert wrd._stale_at_minted(repo, RUN) is True


def test_started_record_does_not_spare_an_idle_run(repo: Path) -> None:
    _park(repo, 60.0)
    path = stage_wait._path(repo, RUN)
    record = json.loads(path.read_text(encoding="utf-8"))
    record["started"] = True
    path.write_text(json.dumps(record), encoding="utf-8")
    assert wrd._stale_at_minted(repo, RUN) is True


def test_no_record_idle_minted_run_is_stale(repo: Path) -> None:
    assert wrd._stale_at_minted(repo, RUN) is True


def test_unreadable_record_falls_through_to_staleness(repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _park(repo, 60.0)

    def boom(*args, **kwargs):
        raise OSError("unreadable")

    monkeypatch.setattr(stage_wait, "read", boom)
    assert wrd._stale_at_minted(repo, RUN) is True
