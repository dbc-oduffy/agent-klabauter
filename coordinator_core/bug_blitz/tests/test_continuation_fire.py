"""The continuation fire: spool once, fire one child once, sweep a dead parent, hold a failed fire and admit it once the cause clears."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import record as spool
from coordinator_core.bug_blitz import continuation_fire as cf
from coordinator_core.bug_blitz.contract import SCRATCH_ROOT
from coordinator_core.ops.dispatch_emit import run_token

PARENT = "20261130T030303Z"


@pytest.fixture(autouse=True)
def _isolated_settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))


def _record(**extra) -> dict:
    return {
        "parent_stamp": PARENT,
        "run_tag": f"bug-blitz-{PARENT}",
        "carried_row_ids": ["r72", "r73"],
        "depth": 0,
        "appetite": "sweep",
        "budget_tokens": None,
        "target_ref": "tests/",
        "session_id": "sess-c",
        "targets": [],
        "parent_token": True,
        **extra,
    }


def _park(root: Path, rec: dict) -> Path:
    run_dir = root / SCRATCH_ROOT / rec["parent_stamp"]
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "continuation.json").write_text(json.dumps(rec), encoding="utf-8")
    return run_dir


class Hook:
    """Stands in for `submit_bug_blitz.evaluate` in continuation mode and for `headless.start`."""

    def __init__(self, root: Path, fail_starts: int = 0, refuse: bool = False):
        self.root, self.fail_starts, self.refuse = root, fail_starts, refuse
        self.evaluated: list = []
        self.started: list = []
        self.marker_at_emit: list = []

    def evaluate(self, payload, *, continuation, run_id):
        self.evaluated.append({"continuation": continuation, "run_id": run_id, "payload": payload})
        marker = cf.read_marker(self.root / SCRATCH_ROOT / continuation["parent_stamp"])
        self.marker_at_emit.append(marker)
        if self.refuse:
            return {"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "no row"}}
        script = self.root / SCRATCH_ROOT / run_id / "blitz.workflow.mjs"
        script.parent.mkdir(parents=True, exist_ok=True)
        script.write_text("export default 1\n", encoding="utf-8")
        return {
            "hookSpecificOutput": {
                "permissionDecision": "allow",
                "updatedInput": {"scriptPath": str(script), "args": {"run_stamp": run_id, "run_token": "t" * 32}},
            }
        }

    def start(self, script_path, **kwargs):
        self.started.append({"script_path": script_path, **kwargs})
        if len(self.started) <= self.fail_starts:
            raise RuntimeError("worker did not spawn")
        return {"state": "running", "fire_id": f"fire-{len(self.started)}"}


def test_spool_writes_one_entry_for_a_parent_that_owes_a_continuation(tmp_path):
    _park(tmp_path, _record())
    assert cf.spool(tmp_path, PARENT) is True
    assert cf.spool(tmp_path, PARENT) is False
    (sid,) = spool.list_pending(str(tmp_path))
    header, payload = spool.read_entry(spool.entry_path(str(tmp_path), sid))
    assert header["session_id"] == "sess-c"
    assert json.loads(payload)["continuation"] == _record()


def test_spool_writes_nothing_for_a_run_that_owes_none(tmp_path):
    (tmp_path / SCRATCH_ROOT / PARENT).mkdir(parents=True)
    assert cf.spool(tmp_path, PARENT) is False
    assert cf.spool(tmp_path, "../escape") is False
    assert spool.list_pending(str(tmp_path)) == []


def test_mint_and_fire_starts_exactly_one_child_through_the_fire_args_channel(tmp_path):
    rec = _record()
    run_dir = _park(tmp_path, rec)
    hook = Hook(tmp_path)
    result = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start)
    child = result["child_stamp"]
    assert result["status"] == "fired" and child != PARENT
    (call,) = hook.started
    assert call["args"] == {"run_stamp": child, "run_token": "t" * 32}
    assert call["run_id"] == child and call["backend"] == "claude" and call["cwd"] == str(tmp_path)
    assert call["expected"] and call["script_path"].endswith("blitz.workflow.mjs")
    (seen,) = hook.evaluated
    assert seen["continuation"] == rec and seen["run_id"] == child
    marker = cf.read_marker(run_dir)
    assert marker["fired"] == "fire-1" and marker["child_stamp"] == child and "fire_args" not in marker


def test_the_marker_names_the_child_before_anything_is_emitted(tmp_path):
    rec = _record()
    _park(tmp_path, rec)
    hook = Hook(tmp_path)
    cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start)
    (marker,) = hook.marker_at_emit
    assert marker["child_stamp"] == hook.evaluated[0]["run_id"] and marker["attempts"] == 1


def test_a_second_mint_and_fire_fires_none(tmp_path):
    rec = _record()
    _park(tmp_path, rec)
    hook = Hook(tmp_path)
    first = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start)
    second = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start)
    assert second["status"] == "already" and second["child_stamp"] == first["child_stamp"]
    assert len(hook.started) == 1 and len(hook.evaluated) == 1
    assert cf.spool(tmp_path, PARENT) is False
    assert cf.has_owed(tmp_path) is False


def test_a_failed_start_retries_the_same_child_and_script_then_fires(tmp_path):
    rec = _record()
    run_dir = _park(tmp_path, rec)
    hook = Hook(tmp_path, fail_starts=1)
    t0 = 1_000_000.0
    held = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start, now=t0)
    assert held["status"] == "held" and "worker did not spawn" in held["fire_failed"] and held["retry_at"] > t0
    failed = cf.read_marker(run_dir)
    assert failed["attempts"] == 1 and "worker did not spawn" in failed["fire_failed"] and not failed.get("fired")
    assert cf.owed(run_dir) is True
    result = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start, now=held["retry_at"])
    assert result["status"] == "fired" and result["child_stamp"] == failed["child_stamp"]
    assert len(hook.evaluated) == 1 and len(hook.started) == 2
    assert hook.started[0]["args"] == hook.started[1]["args"]
    assert "fire_failed" not in cf.read_marker(run_dir)


def test_a_fire_fires_on_the_fourth_call_once_the_cause_clears(tmp_path):
    rec = _record()
    run_dir = _park(tmp_path, rec)
    hook = Hook(tmp_path, fail_starts=3)
    clock = 1_000_000.0
    for _ in range(3):
        held = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start, now=clock)
        assert held["status"] == "held"
        clock = held["retry_at"]
    assert cf.owed(run_dir) is True and cf.read_marker(run_dir)["attempts"] == 3
    result = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start, now=clock)
    assert result["status"] == "fired" and len(hook.started) == 4
    assert cf.owed(run_dir) is False and "fire_failed" not in cf.read_marker(run_dir)


def test_a_held_fire_is_not_retried_before_its_deadline(tmp_path):
    rec = _record()
    run_dir = _park(tmp_path, rec)
    hook = Hook(tmp_path, fail_starts=99)
    t0 = 1_000_000.0
    first = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start, now=t0)
    early = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start, now=t0 + 1)
    assert early["status"] == "held" and early["retry_at"] == first["retry_at"] and len(hook.started) == 1
    assert cf.owed(run_dir) is True
    for _ in range(10):
        late = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start, now=cf.read_marker(run_dir)["retry_at"])
        assert late["status"] == "held"
    assert len(hook.started) == 11 and cf.has_owed(tmp_path) is True


def test_a_refusal_by_the_submit_hook_is_a_failed_attempt(tmp_path):
    rec = _record()
    run_dir = _park(tmp_path, rec)
    hook = Hook(tmp_path, refuse=True)
    result = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start)
    assert result["status"] == "held"
    assert hook.started == [] and "no row" in cf.read_marker(run_dir)["fire_failed"]


def _live_token(monkeypatch, live: bool, claimed: bool = False):
    monkeypatch.setattr(run_token, "is_live", lambda root, stamp: live)
    monkeypatch.setattr(
        run_token, "_read_rec", lambda root, stamp, **kind: {"run_id": stamp} if claimed and kind.get("claimed") else None
    )


def test_sweep_fires_the_child_of_a_parent_whose_token_is_dead(tmp_path, monkeypatch):
    rec = _record()
    _park(tmp_path, rec)
    _live_token(monkeypatch, live=False)
    hook = Hook(tmp_path)
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start) == {"fired": 1, "failed": 0, "held": 0}
    assert len(hook.started) == 1
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start)["fired"] == 0
    assert len(hook.started) == 1


@pytest.mark.parametrize("live,claimed", [(True, False), (False, True)])
def test_sweep_leaves_a_parent_that_still_holds_its_token(tmp_path, monkeypatch, live, claimed):
    _park(tmp_path, _record())
    _live_token(monkeypatch, live=live, claimed=claimed)
    hook = Hook(tmp_path)
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start)["fired"] == 0
    assert hook.started == [] and cf.has_owed(tmp_path) is True


def test_sweep_waits_out_the_token_ttl_for_a_parent_that_minted_no_token(tmp_path, monkeypatch):
    rec = _record(parent_token=False)
    run_dir = _park(tmp_path, rec)
    _live_token(monkeypatch, live=False)
    hook = Hook(tmp_path)
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start)["fired"] == 0
    stale = time.time() - run_token.TTL_SECONDS - 1
    os.utime(run_dir / "continuation.json", (stale, stale))
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start)["fired"] == 1


def test_sweep_holds_with_one_notice_per_period_then_fires_when_the_cause_clears(tmp_path, monkeypatch):
    rec = _record()
    run_dir = _park(tmp_path, rec)
    _live_token(monkeypatch, live=False)
    hook = Hook(tmp_path, fail_starts=5)
    noticed: list = []
    clock = time.time()
    counts = []
    for _ in range(5):
        counts.append(
            cf.sweep(tmp_path, now=clock, evaluate=hook.evaluate, start=hook.start, on_held=lambda r, res: noticed.append(res))
        )
        clock = cf.read_marker(run_dir)["retry_at"]
    assert [c["held"] for c in counts] == [1] * 5 and all(c["failed"] == 0 for c in counts)
    assert len(noticed) == 1 and noticed[0]["status"] == "held" and len(hook.started) == 5
    later = cf.sweep(tmp_path, now=clock, evaluate=hook.evaluate, start=hook.start, on_held=lambda r, res: noticed.append(res))
    assert later == {"fired": 1, "failed": 0, "held": 0} and len(noticed) == 1


def test_sweep_notices_again_after_the_notice_period(tmp_path, monkeypatch):
    _park(tmp_path, _record())
    _live_token(monkeypatch, live=False)
    hook = Hook(tmp_path, fail_starts=99)
    noticed: list = []
    t0 = time.time()
    for at in (t0, t0 + cf.HELD_NOTICE_PERIOD_S + 1):
        cf.sweep(tmp_path, now=at, evaluate=hook.evaluate, start=hook.start, on_held=lambda r, res: noticed.append(res))
    assert len(noticed) == 2


def test_sweep_ignores_a_dir_untouched_past_the_lookback(tmp_path, monkeypatch):
    run_dir = _park(tmp_path, _record())
    _live_token(monkeypatch, live=False)
    old = time.time() - cf.SWEEP_LOOKBACK_S - 60
    os.utime(run_dir, (old, old))
    hook = Hook(tmp_path)
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start)["fired"] == 0
    assert cf.has_owed(tmp_path) is False


def test_sweep_keeps_a_pending_retry_live_past_the_lookback(tmp_path, monkeypatch):
    run_dir = _park(tmp_path, _record())
    _live_token(monkeypatch, live=False)
    hook = Hook(tmp_path, fail_starts=1)
    clock = time.time()
    assert cf.sweep(tmp_path, now=clock, evaluate=hook.evaluate, start=hook.start)["held"] == 1
    old = clock - cf.SWEEP_LOOKBACK_S - 60
    os.utime(run_dir, (old, old))
    later = clock + cf.SWEEP_LOOKBACK_S + cf.BACKOFF_MAX_S
    assert cf.has_owed(tmp_path, now=later) is True
    assert cf.sweep(tmp_path, now=later, evaluate=hook.evaluate, start=hook.start)["fired"] == 1


def test_the_child_stamp_is_never_the_parent_or_an_existing_run_dir(tmp_path):
    rec = _record()
    _park(tmp_path, rec)
    now = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    (tmp_path / SCRATCH_ROOT / now).mkdir(parents=True, exist_ok=True)
    hook = Hook(tmp_path)
    child = cf.mint_and_fire(tmp_path, rec, evaluate=hook.evaluate, start=hook.start)["child_stamp"]
    assert child not in (PARENT, now)


def _owner_verdict(monkeypatch, live: bool, basis: str) -> list:
    from coordinator_core.ops.dispatch_emit import handoff_start
    from coordinator_core.session import liveness

    told: list = []
    monkeypatch.setattr(liveness, "session_live_with_basis", lambda *a, **k: (live, basis))
    monkeypatch.setattr(handoff_start, "notify", lambda root, run_id, owner, key, text: told.append((owner, text)) or True)
    return told


@pytest.mark.parametrize("live,basis", [(True, "process"), (False, "recency-window"), (False, "recency-window-mtime")])
def test_an_owner_that_may_be_there_is_told_once_and_nothing_starts(tmp_path, monkeypatch, live, basis):
    run_dir = _park(tmp_path, _record())
    _live_token(monkeypatch, live=False)
    told = _owner_verdict(monkeypatch, live, basis)
    hook = Hook(tmp_path)
    first = cf.mint_and_fire(tmp_path, _record(), evaluate=hook.evaluate, start=hook.start)
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start) == {"fired": 0, "failed": 0, "held": 0}
    assert first["status"] == "theirs" and hook.started == [] and len(hook.evaluated) == 1
    ((owner, text),) = told
    assert owner == "sess-c" and cf.read_marker(run_dir)["script_path"] in text
    assert cf.owed(run_dir) is True

    _owner_verdict(monkeypatch, False, "process")
    assert cf.sweep(tmp_path, evaluate=hook.evaluate, start=hook.start)["fired"] == 1
    assert hook.started[0]["run_id"] == first["child_stamp"]


def test_a_child_its_owner_took_up_is_not_started_once_that_owner_is_gone(tmp_path, monkeypatch):
    run_dir = _park(tmp_path, _record())
    _owner_verdict(monkeypatch, True, "process")
    hook = Hook(tmp_path)
    child = cf.mint_and_fire(tmp_path, _record(), evaluate=hook.evaluate, start=hook.start)["child_stamp"]
    monkeypatch.setattr(run_token, "_present", lambda root, run_id, **kind: run_id == child and bool(kind.get("spent")))
    _owner_verdict(monkeypatch, False, "process")
    assert cf.mint_and_fire(tmp_path, _record(), evaluate=hook.evaluate, start=hook.start)["status"] == "already"
    assert hook.started == [] and cf.owed(run_dir) is False
