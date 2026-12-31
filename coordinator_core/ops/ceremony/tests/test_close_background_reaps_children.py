"""close_background.main records the children its legs spawn with `record_owner=` and reaps them on exit."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import psutil
import pytest

from coordinator_core.ops import engine_children as ec
from coordinator_core.ops.ceremony import close_background as cb
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.ops.dispatch_emit import run_close
from coordinator_core.ops.dispatch_emit.run_close import LegResult

RUN = "run-reap"
LEG = "baton-drain"


@pytest.fixture()
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "settings-home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.delenv(ec.OWNER_ENV, raising=False)
    root = tmp_path / "repo"
    root.mkdir()
    (root / "sleeper.py").write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    run_close.write_close_job(root, RUN, (LEG,), datetime.now().astimezone() + timedelta(minutes=10))
    monkeypatch.setattr("coordinator_core.git.git_dir.resolve_git_common_dir", lambda r: Path(r) / ".git")
    started: list[int] = []
    yield root, home, started
    for pid in started:
        try:
            psutil.Process(pid).kill()
        except Exception:  # noqa: BLE001
            pass


def _gone(pid: int, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not ec._alive(pid):
            return True
        time.sleep(0.05)
    return not ec._alive(pid)


def _run_main(root: Path, monkeypatch: pytest.MonkeyPatch, leg) -> int:
    monkeypatch.setitem(cb.DEFAULT_RUNNERS, LEG, leg)
    return cb.main([RUN, "--root", str(root), "--params", json.dumps({"claimed_batons": []})])


def _spawning_leg(root: Path, started: list, extra=None):
    def leg(ctx) -> LegResult:
        assert ec.owner_key() is not None
        assert detached_spawn.spawn_detached(str(root), "sleeper.py", record_owner=ec.owner_key())
        pids = [e["pid"] for e in ec._read_entries(ec.ledger_path(ec.owner_key()))]
        started.extend(pids)
        if extra:
            extra(pids)
        return LegResult("ran", "spawned")

    return leg


def test_a_leg_child_recorded_through_spawn_detached_is_gone_after_main_returns(job, monkeypatch) -> None:
    root, home, started = job
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    owners: list[str] = []
    inner = _spawning_leg(root, started)

    def leg(ctx) -> LegResult:
        owners.append(ec.owner_key())
        return inner(ctx)

    try:
        assert _run_main(root, monkeypatch, leg) == 0
        (child,) = started
        (owner,) = owners
        assert _gone(child)
        assert ec._alive(bystander.pid)
        assert not ec.ledger_path(owner).exists()
    finally:
        bystander.kill()
        bystander.wait(timeout=5)


def test_a_handed_back_child_survives_main_with_a_handback_receipt(job, monkeypatch) -> None:
    root, home, started = job
    handed: dict = {}

    def hand_back(pids) -> None:
        pid = pids[0]
        birth = ec.process_birth(pid)
        result = ec.hand_back(ec.owner_key(), pid, "project-rag", {"pid": pid, "birth": birth})
        assert result["ok"] is True
        handed.update(pid=pid, birth=birth)

    assert _run_main(root, monkeypatch, _spawning_leg(root, started, hand_back)) == 0
    assert ec._alive(handed["pid"])
    lines = (home / ec.LEDGER_KEY / ec.HANDBACKS_FILE).read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    receipt = json.loads(lines[0])
    assert receipt["child_pid"] == handed["pid"] and receipt["new_owner"] == "project-rag"
    assert abs(receipt["birth"] - handed["birth"]) < 1


def test_main_adopts_its_own_owner_key_and_reaps_even_when_a_leg_raises(job, monkeypatch) -> None:
    root, home, started = job

    def leg(ctx) -> LegResult:
        assert detached_spawn.spawn_detached(str(root), "sleeper.py", record_owner=ec.owner_key())
        started.extend(e["pid"] for e in ec._read_entries(ec.ledger_path(ec.owner_key())))
        raise ValueError("leg broke")

    monkeypatch.setitem(cb.DEFAULT_RUNNERS, LEG, leg)
    try:
        cb.main([RUN, "--root", str(root), "--params", "{}"])
    except Exception:  # noqa: BLE001 - run_background's own handling of a raising leg is not under test
        pass
    assert started and _gone(started[0])
