"""A settled `stranded_wait.on_idle_tick` pass opens and lists nothing while a repo's records are unchanged."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from coordinator_core.ops.dispatch_emit import run_token, stage_wait, stranded_wait
from coordinator_core.ops.dispatch_emit.tests._git_fixture import seed_repo

pytestmark = pytest.mark.complete

RUN_DIRS = 120
LIVE_WAITS = 4
TICK_STEP_S = 5.0
MAX_PASSES = 8
AGED_PASSES = 2
SIZING = "state/sizings/waits.yaml"
GATE_FILE = "state/gate/ready.txt"
_EVENTS = ("open", "os.listdir", "os.scandir")


class _Audit:
    """Opens and listings made on the thread that armed it."""

    def __init__(self) -> None:
        self.local = threading.local()
        self.opens: list = []
        self.listings: list = []

    def hook(self, event: str, args: tuple) -> None:
        if event in _EVENTS and getattr(self.local, "armed", False):
            (self.opens if event == "open" else self.listings).append(str(args[0]))


_AUDIT = _Audit()
sys.addaudithook(_AUDIT.hook)


def _age_tree(root: Path) -> None:
    aged = time.time() - 3600
    for folder, dirs, files in os.walk(root):
        for name in files + dirs:
            os.utime(Path(folder) / name, (aged, aged))
        os.utime(folder, (aged, aged))


def _owner(index: int) -> str:
    return f"ask-20261102T0000{index:02d}-{index + 1000:06x}"


def _waiter(index: int) -> str:
    return f"ask-20261103T0000{index:02d}-{index + 2000:06x}"


def _seed(repo: Path) -> None:
    for index in range(RUN_DIRS):
        rd = repo / "state" / "warp" / f"ask-20261101T0000{index % 60:02d}-{index:06x}"
        rd.mkdir(parents=True)
        (rd / "halted.json").write_text(json.dumps({"status": "landed", "sha": "a" * 40}), encoding="utf-8")
        (rd / "run-stage.json").write_text(json.dumps({"stage": "complete"}), encoding="utf-8")
    for index in range(LIVE_WAITS):
        run_token.mint(repo, _owner(index), "o.mjs", marker=True, session_id=f"owner-{index}", sizing_rel=SIZING)
        run_token.mint(repo, _waiter(index), "w.mjs", marker=True, session_id=f"waiter-{index}", sizing_rel=SIZING)
        stage_wait.park(
            repo, _waiter(index), [{"kind": "run_end", "ref": _owner(index)}], [], session_id=f"waiter-{index}",
            sizing_rel=SIZING, reason="co-tenant-wait",
        )
    gated = _waiter(LIVE_WAITS)
    run_token.mint(repo, gated, "w.mjs", marker=True, session_id="waiter-gated", sizing_rel=SIZING)
    stage_wait.park(
        repo, gated, [{"kind": "file_state", "ref": GATE_FILE}], [], session_id="waiter-gated", sizing_rel=SIZING,
        reason="co-tenant-wait",
    )


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    root = seed_repo(tmp_path / "repo")
    monkeypatch.setattr(stranded_wait.recovery_roots, "registered_roots", lambda: frozenset({root.resolve()}))
    _seed(root)
    return root


def _pass(repo: Path, moment: float) -> tuple:
    _AUDIT.opens, _AUDIT.listings = [], []
    _AUDIT.local.armed = True
    try:
        acted = stranded_wait.on_idle_tick([repo], now=moment)
    finally:
        _AUDIT.local.armed = False
    return acted, list(_AUDIT.opens), list(_AUDIT.listings)


def _settle(repo: Path, moment: float) -> float:
    """Pass after pass (records aged after each of the first `AGED_PASSES`) until a pass opens and lists nothing; the next moment."""
    for index in range(MAX_PASSES):
        acted, opens, listings = _pass(repo, moment)
        moment += TICK_STEP_S
        if not (opens or listings):
            return moment
        assert acted is False
        if index < AGED_PASSES:
            _age_tree(repo)
            _age_tree(repo.parent / "settings")
    pytest.fail(f"never settled: {len(opens)} opens {len(listings)} listings: {(opens + listings)[:6]}")


def test_a_settled_pass_over_many_run_dirs_and_waits_opens_and_lists_nothing(repo) -> None:
    moment = _settle(repo, time.time())

    for _ in range(3):
        acted, opens, listings = _pass(repo, moment)
        moment += TICK_STEP_S
        assert (acted, opens, listings) == (False, [], [])
    assert all(stage_wait.read(repo, _waiter(i))["started"] is False for i in range(LIVE_WAITS + 1))


def test_a_blocker_ending_wakes_its_waiter_after_the_pass_settled(repo) -> None:
    moment = _settle(repo, time.time())
    marker = repo / "state" / "warp" / _owner(0) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": "landed", "sha": "b" * 40}), encoding="utf-8")
    run_token._record_path(repo, _owner(0)).unlink()

    acted, opens, _listings = _pass(repo, moment)

    assert acted is True and opens
    assert stage_wait.read(repo, _waiter(0))["started"] is True
    assert stage_wait.read(repo, _waiter(1))["started"] is False


def test_a_watched_file_appearing_wakes_its_waiter_after_the_pass_settled(repo) -> None:
    moment = _settle(repo, time.time())
    gate = repo / GATE_FILE
    gate.parent.mkdir(parents=True)
    gate.write_text("ready\n", encoding="utf-8")

    acted, _opens, _listings = _pass(repo, moment)

    assert acted is True
    assert stage_wait.read(repo, _waiter(LIVE_WAITS))["started"] is True


def test_a_judgement_lapses_after_the_revalidation_window(repo) -> None:
    moment = _settle(repo, time.time())

    _acted, opens, listings = _pass(repo, moment + stranded_wait.REVALIDATE_S + 1)

    assert opens or listings
