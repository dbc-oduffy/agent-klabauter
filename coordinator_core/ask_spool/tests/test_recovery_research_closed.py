"""A recovery entry for a sizing whose research already closed is refused by `drain.recovery_obstruction` and never spooled."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.benchmarks import predecessor_never_cleared_replay as replay
from coordinator_core.ops.dispatch_emit import pending_oracle
from coordinator_core.ops.dispatch_emit.pipeline_contract import RUN_DIR_ROOT

RESEARCH = "pipeline-research-20261212T231433-40c2b9"
OTHER_PREDECESSOR = "ask-20261104T090001-cccccc"


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _no_spawn(*_args, **_kwargs):
    raise AssertionError("the closed-research probe must not spawn a process")


def _research_run(root: Path, *, finished: bool = True) -> None:
    scratch = root / RUN_DIR_ROOT
    (scratch / RESEARCH).mkdir(parents=True, exist_ok=True)
    (scratch / f"{RESEARCH}.workflow.mjs").write_text(
        f'research.close({{"sizing": {json.dumps(replay.SIZING)}}})', encoding="utf-8")
    (scratch / f"{RESEARCH}.workflow.mjs.emitted.json").write_text("{}", encoding="utf-8")
    if finished:
        (scratch / RESEARCH / "finished.md").write_text("done\n", encoding="utf-8")
        (scratch / RESEARCH / "ledger-gate.json").write_text('{"ok": true}', encoding="utf-8")


def _trail(root: Path) -> None:
    trail = root / "docs" / "research" / "topic" / RESEARCH
    trail.mkdir(parents=True, exist_ok=True)
    (trail / "trail.yaml").write_text(f"run_id: {json.dumps(RESEARCH)}\n", encoding="utf-8")


def _event(root: Path) -> dict:
    return {"repo": str(root), "delivery_id": "delivery",
            "clearing_witness": {"kind": "run_landed", "ref": "ask-20261104T090000-aaaaaa", "sha": "a" * 40}}


def test_a_sizing_with_a_closed_research_record_is_terminal_and_spools_nothing(tmp_path, monkeypatch):
    fx = replay.build(tmp_path / "repo", monkeypatch)
    root = fx.root
    assert drain.recovery_obstruction(root, replay.PREDECESSOR, replay.SIZING) is None
    _research_run(root)
    _trail(root)
    before = sorted(record.list_pending(str(root)))
    monkeypatch.setattr(subprocess, "Popen", _no_spawn)

    assert drain.recovery_obstruction(root, replay.PREDECESSOR, replay.SIZING) == ("terminal", f"research_closed: {RESEARCH}")
    assert pending_oracle.spool_refire(
        root, OTHER_PREDECESSOR, replay.SIZING, 5, prior=4, recovery_event=_event(root)) is False
    assert sorted(record.list_pending(str(root))) == before


def test_a_research_run_without_a_trail_record_does_not_obstruct(tmp_path, monkeypatch):
    fx = replay.build(tmp_path / "repo", monkeypatch)
    _research_run(fx.root)
    assert drain.recovery_obstruction(fx.root, replay.PREDECESSOR, replay.SIZING) is None


def test_a_trail_record_for_an_unfinished_research_run_does_not_obstruct(tmp_path, monkeypatch):
    fx = replay.build(tmp_path / "repo", monkeypatch)
    _research_run(fx.root, finished=False)
    _trail(fx.root)
    assert drain.recovery_obstruction(fx.root, replay.PREDECESSOR, replay.SIZING) is None


def test_a_published_entry_held_before_the_close_is_retired_at_drain_time(tmp_path, monkeypatch):
    fx = replay.build(tmp_path / "repo", monkeypatch)
    _research_run(fx.root)
    _trail(fx.root)
    replay.drain_once(fx)
    suffix, _header = replay.entry(fx)
    assert suffix not in (record.PENDING_SUFFIX, record.CLAIMED_SUFFIX)
    assert fx.engine.calls == 0 and fx.fire.calls == 0
