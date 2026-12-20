"""The never-launched sweep leaves alone a run held by `run.hold` and a run whose fire already executed."""

from __future__ import annotations

import json
import os

import pytest

from coordinator_core.ask_spool import drain
from coordinator_core.group_em import gem_home
from coordinator_core.ops.dispatch_emit import run_hold
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, write_run_stage_at
from coordinator_core.session_hub_path import hub_for_common

NOW = 1_800_000_000.0
RUN = "ask-20261220T010852-adf6d9"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(gem_home, "gem_holder", lambda: None)


@pytest.fixture
def ask(tmp_path):
    root = tmp_path
    rd = root / RECORD_DIR_ROOT / RUN
    rd.mkdir(parents=True)
    write_run_stage_at(rd, "minted", session_id="owner-sess")
    script = root / RUN_DIR_ROOT / f"{RUN}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("// script", encoding="utf-8")
    return root, rd


def _sweep(root, rd):
    os.utime(rd, (NOW - 1000, NOW - 1000))
    fired = []
    drain.run(str(root), now=NOW, fire=lambda _root, run_id: fired.append(run_id) or {"fire_id": "f", "state": "running"})
    return fired


def _fire_record(root, *, executed, **fields):
    home = hub_for_common(root / ".git") / "workflow-fires"
    artifacts = home / "headless" / "a1"
    artifacts.mkdir(parents=True)
    if executed:
        (artifacts / "journal.jsonl").write_text("{}\n", encoding="utf-8")
    (home / "a1.json").write_text(
        json.dumps({"fire_id": "a1", "run_id": RUN, "state": "exited", "exit_code": 1, "artifact_dir": str(artifacts), **fields}),
        encoding="utf-8",
    )


def test_a_run_no_fire_ever_executed_is_refired(ask):
    assert _sweep(*ask) == [RUN]


def test_a_run_whose_fire_executed_and_exited_is_not_refired(ask):
    _fire_record(ask[0], executed=True)
    assert _sweep(*ask) == []
    assert not (ask[1] / "halted.json").exists()


def test_an_executed_fire_whose_artifacts_were_pruned_is_not_refired(ask):
    _fire_record(ask[0], executed=False, execution_started=True)
    assert _sweep(*ask) == []


@pytest.mark.parametrize("started", [False, None])
def test_a_fire_that_exited_before_execution_does_not_stop_the_refire(ask, started):
    _fire_record(ask[0], executed=False, execution_started=started)
    assert _sweep(*ask) == [RUN]


@pytest.mark.parametrize("readable", [True, False])
def test_a_held_run_is_not_refired_and_is_refired_once_released(ask, readable):
    root, rd = ask
    if readable:
        run_hold.write_hold(rd, run_hold.HeldRun("owner-sess", "EM hold, no PM turn", "the fix is installed"))
    else:
        (rd / run_hold.HELD_FILE).write_text("not json", encoding="utf-8")
    assert _sweep(root, rd) == []
    run_hold.clear_hold(rd)
    assert _sweep(root, rd) == [RUN]
