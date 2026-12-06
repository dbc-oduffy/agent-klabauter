"""`dispatch.ask_stage` parks a run on `run_landed` of a live predecessor run instead of dropping its held rows."""

from __future__ import annotations

import time
from pathlib import Path

from coordinator_core.ask_spool import held
from coordinator_core.ops.dispatch_emit import run_token, stage_wait
from coordinator_core.ops.dispatch_emit.ask_contract import PARKED_REPLY_KEY
from coordinator_core.ops.dispatch_emit.ask_stage import STAGE_WAIT_PARKED, _handler
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_refuses_criterion_blocking_drops import (
    _HELD,
    _TAIL,
    PLAN_REL,
    RUN,
    SIZING,
    _setup,
)
from coordinator_core.ops.dispatch_emit.tests.test_ask_stage_resume_added_rows import _row

SCRIPT = "scratch/warp/run.workflow.mjs"


def _pred_id() -> str:
    return f"warp-s-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 60))}-abcdef"


def _stage(root: Path) -> dict:
    return _handler({"run_id": RUN, "plan_path": PLAN_REL}, repo_root=root)


def _staging_drops(root: Path) -> int:
    return sum(p.read_text(encoding="utf-8").count('"staging_drop"') for p in root.rglob("notes.jsonl"))


def test_live_predecessor_run_parks_the_run_and_writes_no_drop(tmp_path):
    _setup(tmp_path, "open", _row("A") + _HELD + _TAIL)
    pred = _pred_id()
    run_token.mint(tmp_path, pred, SCRIPT, session_id="s1", sizing_rel=SIZING)

    reply = _stage(tmp_path)

    assert reply[PARKED_REPLY_KEY] == STAGE_WAIT_PARKED
    assert reply["waiting"]["blockers"] == [pred]
    record = stage_wait.read(tmp_path, RUN)
    assert [(b["kind"], b["ref"]) for b in record["typed_blockers"]] == [("run_landed", pred)]
    assert record["reason"] == "depends-on-plan"
    assert _staging_drops(tmp_path) == 0
    assert "error" not in reply and not list(tmp_path.rglob("manifest.json"))


def test_zero_dispatchable_run_parks_too(tmp_path):
    _setup(tmp_path, "open", _HELD)
    pred = _pred_id()
    run_token.mint(tmp_path, pred, SCRIPT, session_id="s1", sizing_rel=SIZING)

    reply = _stage(tmp_path)

    assert reply[PARKED_REPLY_KEY] == STAGE_WAIT_PARKED
    assert _staging_drops(tmp_path) == 0


def test_no_predecessor_run_still_drops_and_refuses(tmp_path):
    _setup(tmp_path, "open", _row("A") + _HELD)

    reply = _stage(tmp_path)

    assert reply["error"].startswith("CRITERION-UNREACHABLE-AT-STAGING:")
    assert stage_wait.read(tmp_path, RUN) is None
    assert _staging_drops(tmp_path) == 1


def _queue_ask(root: Path, sizing: str, monkeypatch, tag: str = "q") -> str:
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(root / "settings"))
    payload = {"tool_input": {"args": {"sizing": sizing}}}
    return held.hold(
        root, payload, [{"kind": "run_landed", "ref": "warp-s-20261130T000000-000000"}],
        session_id="s1", tool_use_id=f"tu-{tag}",
    )


def test_queued_predecessor_ask_with_no_run_parks_on_its_spool_ref(tmp_path, monkeypatch):
    _setup(tmp_path, "open", _row("A") + _HELD + _TAIL)
    spool_id = _queue_ask(tmp_path, SIZING, monkeypatch)

    reply = _stage(tmp_path)

    assert reply[PARKED_REPLY_KEY] == STAGE_WAIT_PARKED
    record = stage_wait.read(tmp_path, RUN)
    assert [(b["kind"], b["ref"]) for b in record["typed_blockers"]] == [("run_landed", f"spool:{spool_id}")]
    assert record["reason"] == "depends-on-plan"
    assert _staging_drops(tmp_path) == 0
    assert "error" not in reply and not list(tmp_path.rglob("manifest.json"))


def test_a_live_run_wins_over_a_queued_ask(tmp_path, monkeypatch):
    _setup(tmp_path, "open", _row("A") + _HELD)
    _queue_ask(tmp_path, SIZING, monkeypatch)
    pred = _pred_id()
    run_token.mint(tmp_path, pred, SCRIPT, session_id="s1", sizing_rel=SIZING)

    _stage(tmp_path)

    assert [b["ref"] for b in stage_wait.read(tmp_path, RUN)["typed_blockers"]] == [pred]


def test_a_queued_ask_for_another_sizing_still_drops_and_refuses(tmp_path, monkeypatch):
    _setup(tmp_path, "open", _row("A") + _HELD)
    _queue_ask(tmp_path, "state/sizings/other.yaml", monkeypatch)

    reply = _stage(tmp_path)

    assert reply["error"].startswith("CRITERION-UNREACHABLE-AT-STAGING:")
    assert stage_wait.read(tmp_path, RUN) is None
    assert _staging_drops(tmp_path) == 1


def test_run_bound_to_another_sizing_does_not_park(tmp_path):
    _setup(tmp_path, "open", _row("A") + _HELD)
    run_token.mint(tmp_path, _pred_id(), SCRIPT, session_id="s1", sizing_rel="state/sizings/other.yaml")

    assert _stage(tmp_path)["error"].startswith("CRITERION-UNREACHABLE-AT-STAGING:")
