"""paused_runs lists a halted run whose queued auto-refire outlived SUCCESSOR_DEADLINE_S with no successor."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run, run_hold
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.unlanded_ask import SUCCESSOR_DEADLINE_S
from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_DIR, STATE_FILE

STEM = "state/sizings/2026-12-11-orphan.yaml"
RUN = "warp-2026-12-11-orphan-20261211T000000-aaaaaa"
NEWER = "warp-2026-12-11-orphan-20261211T010000-bbbbbb"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".git").mkdir()
    (tmp_path / STEM).parent.mkdir(parents=True)
    (tmp_path / STEM).write_text("schema: sizing-object\n", encoding="utf-8")
    halted_run.write_halt_marker(record_dir(tmp_path, RUN), halted="criterion_not_met", sizing_rel=STEM, run_base_sha="a" * 40)
    return tmp_path


def _ledger(repo: Path, *, age: float, published: list | None = None, settled: bool = False) -> None:
    state = {
        "notified": {"k": {"run": RUN, "cause": "refired"}},
        "sizings": {STEM: {"published": published or [RUN], "last_refire_at": time.time() - age, "attempts": 1}},
    }
    if settled:
        state["settled"] = {RUN: True}
    path = repo / STATE_DIR / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state), encoding="utf-8")


def _pauses(repo: Path) -> dict:
    return {row["run_id"]: row for row in halt_pauses.paused_runs(repo)["pauses"]}


def _minted_entry(repo: Path, **header_extra) -> None:
    payload = json.dumps({"tool_input": {"args": {"resume_run_id": RUN, "sizing": STEM}}}).encode()
    spool_id, _ = spool.spool_ask(
        str(repo), payload, session_id="s", reason="unlanded-ask:x",
        header_extra={"recovery_event": {"delivery_id": "d"}, **header_extra},
    )
    os.rename(spool.entry_path(str(repo), spool_id), spool.entry_path(str(repo), spool_id, spool.MINTED_SUFFIX))


def test_ac1_a_refire_past_the_deadline_is_listed_as_failed_refire(repo: Path) -> None:
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1)
    row = _pauses(repo)[RUN]
    assert row["cause"].startswith("failed-refire:")
    assert "attempt 1" in row["cause"] and "produced no successor fire id" in row["cause"]
    assert halt_pauses.RESUME_PAUSED_OP not in row["resume_command"]


def test_ac2_a_fresh_queued_refire_stays_out_of_pauses(repo: Path) -> None:
    _ledger(repo, age=60)
    assert RUN not in _pauses(repo)


def test_ac3_a_minted_spool_entry_does_not_hide_a_stale_refire(repo: Path) -> None:
    _minted_entry(repo)
    _ledger(repo, age=60)
    assert RUN not in _pauses(repo)
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1)
    assert _pauses(repo)[RUN]["cause"].startswith("failed-refire:")


def test_fire_indeterminate_entry_reads_indeterminate(repo: Path) -> None:
    _minted_entry(repo, fire_indeterminate=True)
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1)
    assert "fire indeterminate" in _pauses(repo)[RUN]["cause"]


CHILD = "pipeline-research-20261211T000100-cccccc"
CHILD_FIRE = "255081efc7c14e6093d6469f0d7918b4"


def _child_fire(repo: Path, *, outcome: str = "not_landed") -> None:
    from coordinator_core.session_hub_path import hub_for_common

    registry = hub_for_common(repo / ".git") / "workflow-fires"
    registry.mkdir(parents=True, exist_ok=True)
    record = {"fire_id": CHILD_FIRE, "run_id": CHILD, "outcome": outcome}
    (registry / f"{CHILD_FIRE}.json").write_text(json.dumps(record), encoding="utf-8")


def test_a_child_runner_that_fired_is_named_instead_of_no_successor_fire_id(repo: Path) -> None:
    _minted_entry(repo, run_id=CHILD)
    _child_fire(repo)
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1)
    cause = _pauses(repo)[RUN]["cause"]
    assert cause.startswith("failed-refire:")
    assert CHILD in cause and CHILD_FIRE in cause and "not_landed" in cause
    assert "produced no successor fire id" not in cause


def test_a_child_run_without_a_fire_record_keeps_the_no_successor_wording(repo: Path) -> None:
    _minted_entry(repo, run_id=CHILD)
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1)
    assert "produced no successor fire id" in _pauses(repo)[RUN]["cause"]


def test_ac4_a_later_run_of_the_sizing_is_not_failed_refire(repo: Path) -> None:
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1, published=[NEWER, RUN])
    assert RUN not in _pauses(repo)


def test_ac6_an_active_hold_is_not_failed_refire(repo: Path) -> None:
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1)
    run_hold.write_hold(record_dir(repo, RUN), run_hold.HeldRun("sess", "turn-1", "released"))
    assert RUN not in _pauses(repo)


def test_ac7_a_settled_run_stays_out_of_pauses(repo: Path) -> None:
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1, settled=True)
    assert RUN not in _pauses(repo)


def test_ac8_a_refire_silent_status_does_not_overwrite_the_failed_refire_cause(repo: Path) -> None:
    _ledger(repo, age=SUCCESSOR_DEADLINE_S + 1)
    path = repo / STATE_DIR / STATE_FILE
    state = json.loads(path.read_text(encoding="utf-8"))
    state["notified"]["silent"] = {
        "run": RUN, "cause": "refire-silent", "status": {"cause": "refire queued, advisory", "owner": "x"},
    }
    path.write_text(json.dumps(state), encoding="utf-8")
    assert _pauses(repo)[RUN]["cause"].startswith("failed-refire:")


def test_a_malformed_ledger_entry_never_raises(repo: Path) -> None:
    path = repo / STATE_DIR / STATE_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sizings": {STEM: {"published": [RUN], "last_refire_at": "x"}, "b": 3}}), encoding="utf-8")
    assert halt_pauses.paused_runs(repo)["exit_code"] == 0
