"""A same-handle recovery entry binds to the live run that resumed its halt, or ends in a named terminal with one remedy."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, record
from coordinator_core.ops.dispatch_emit import halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, RUN_DIR_ROOT, record_dir, write_run_stage_at

_RUN = "ask-20261129T211524-d9664c"
_SIZING = "state/sizings/2026-12/resume-fixture.yaml"
_SUCCESSOR = "warp-resume-fixture-20261201T000000-aaaaaa"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(drain, "_gem_session", lambda: None)


def _edit(root, sid, suffix, change):
    path = record.entry_path(str(root), sid, suffix)
    header, payload = record.read_entry(path)
    drain._rewrite(path, change(header), payload)


def _same_halt_recovery_fixture(root, monkeypatch, run_id=_RUN, suffix="ba9a95"):
    """A minted same-handle recovery entry over a `halted` marker with no mint witness (an unverifiable halt)."""
    script = root / RUN_DIR_ROOT / f"resume-{run_id}-{suffix}.launcher.workflow.mjs"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"// recovery launcher")
    sid = "a1b2c3d4e5f60718"
    path = _mint_entry(root, sid, run_id, script)
    marker = record_dir(root, run_id) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": "halted", "halted": "ledger-check", "sizing_rel": _SIZING}), encoding="utf-8")
    os.utime(marker, (5.0, 5.0))
    monkeypatch.setattr(drain, "_recovery_gate", lambda *args, **kwargs: None)
    return sid, path, marker, script


def _mint_entry(root, sid, run_id, script):
    payload = json.dumps({
        "tool_name": "mcp__coordinator__invoke",
        "tool_input": {"op": "dispatch.ask", "args": {"sizing": _SIZING, "resume_run_id": run_id}},
    }).encode()
    header = {
        "spool_id": sid, "session_id": "sess1", "spooled_at": 1.0, "minted_at": 10.0, "minted_here": True,
        "run_id": run_id, "recovery_event": {"delivery_id": "delivery"}, "script_path": str(script),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(), "fire_attempts": 0,
    }
    path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    drain._rewrite(path, header, payload)
    drain._owe_fire(str(root), sid, 10.0)
    return path


def _resume(root, successor_stage):
    """Flip the predecessor's halt to `resumed` and write a real successor run dir chained through `resumed_from`."""
    marker = record_dir(root, _RUN) / "halted.json"
    marker.write_text(json.dumps({"status": "resumed", "sizing_rel": _SIZING}), encoding="utf-8")
    os.utime(marker, (5.0, 5.0))
    rdir = root / RECORD_DIR_ROOT / _SUCCESSOR
    rdir.mkdir(parents=True)
    (rdir / "run.json").write_text(json.dumps({"resumed_from": _RUN, "sizing_rel": _SIZING}), encoding="utf-8")
    if successor_stage:
        write_run_stage_at(rdir, successor_stage)


def _notices(root):
    directory = Path(record.spool_dir(str(root))) / drain.NOTICES_DIR
    lines = []
    for name in sorted(os.listdir(directory)) if directory.is_dir() else []:
        lines += [json.loads(line) for line in (directory / name).read_text(encoding="utf-8").splitlines() if line]
    return lines


def test_a_resumed_halt_rebinds_to_its_live_successor_and_fires_once(tmp_path, monkeypatch):
    sid, path, _, _ = _same_halt_recovery_fixture(tmp_path, monkeypatch)
    _resume(tmp_path, None)
    # a stage-less successor reads as a minted-only shell; the rebind is exercised, not the shell filter
    monkeypatch.setattr(halted_run, "_is_shell", lambda run_dir: False)
    fired = []

    def fire(root, firing_run):
        fired.append((root, firing_run))
        return {"fire_id": "successor-fire", "state": "running"}

    drain._fire_minted(str(tmp_path), fire, 20.0)
    header, _ = record.read_entry(path)
    assert header["run_id"] == _SUCCESSOR and header["rebound_from"] == _RUN
    assert fired == [(tmp_path, _SUCCESSOR)]
    assert header["fired"] == "successor-fire"
    assert not str((header.get("recovery_wait") or {}).get("cause", "")).startswith("recovery_halt_unverified")
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))


def test_a_successor_past_minted_retires_the_entry_bound_to_it_and_fires_nothing(tmp_path, monkeypatch):
    sid, path, _, _ = _same_halt_recovery_fixture(tmp_path, monkeypatch)
    _resume(tmp_path, "staged")

    def unexpected_fire(*args):
        pytest.fail("a successor already executing is not launched again")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    header, _ = record.read_entry(path)
    assert header["recovery_retired"] == f"bound-to-successor:{_SUCCESSOR}"
    assert header["run_id"] == _SUCCESSOR and header["rebound_from"] == _RUN
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))
    assert [n["status"] for n in _notices(tmp_path)] == ["bound_to_successor"]


def test_an_unverifiable_halt_at_the_hold_cap_retires_with_one_notice_and_one_remedy(tmp_path, monkeypatch):
    sid, path, _, _ = _same_halt_recovery_fixture(tmp_path, monkeypatch)
    _edit(tmp_path, sid, record.MINTED_SUFFIX, lambda h: {**h, "fire_attempts": drain.PREDECESSOR_HOLD_CAP})

    def unexpected_fire(*args):
        pytest.fail("a capped unverifiable halt must not dispatch")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    header, _ = record.read_entry(path)
    assert header["recovery_retired"] == drain.RECOVERY_HALT_UNVERIFIED_CAPPED
    assert "recovery_wait" not in header and "recovery_launch_claim" not in header
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))
    notices = _notices(tmp_path)
    assert len(notices) == 1
    assert notices[0]["status"] == drain.RECOVERY_HALT_UNVERIFIED_CAPPED
    assert notices[0]["remedies"] == [f"ask_spool.withdraw {sid}"]


def _resume_mint_entry(root, sid="b1b2b3b4b5b60718", run_id=_RUN, minted_at=10.0, with_script=True):
    """A drain-minted resume entry (no `recovery_event`) whose halted marker the mint already consumed (`resumed`)."""
    script = root / RUN_DIR_ROOT / f"{run_id}.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    if with_script:
        script.write_bytes(b"// resume launcher")
    header = {"spool_id": sid, "session_id": "sess1", "spooled_at": 1.0, "minted_at": minted_at, "minted_here": True, "run_id": run_id}
    path = record.entry_path(str(root), sid, record.MINTED_SUFFIX)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    drain._rewrite(path, header, json.dumps({"tool_name": "Workflow", "tool_input": {"name": "ask"}}).encode())
    drain._owe_fire(str(root), sid, minted_at)
    marker = record_dir(root, run_id) / "halted.json"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(json.dumps({"status": "resumed", "sizing_rel": _SIZING}), encoding="utf-8")
    return sid, path


def test_n1_a_resume_mint_with_its_halted_marker_consumed_is_fired_once(tmp_path):
    sid, path = _resume_mint_entry(tmp_path)
    fired = []

    def fire(root, firing_run, **kw):
        fired.append(firing_run)
        # The host records the fire on the run stage: the run has a runner, so no relaunch is owed.
        (record_dir(tmp_path, firing_run) / "run-stage.json").write_text(
            json.dumps({"stage": "staged", "fire_id": "resume-fire"}), encoding="utf-8"
        )
        return {"fire_id": "resume-fire", "state": "running"}

    drain._fire_minted(str(tmp_path), fire, 20.0)
    drain._fire_minted(str(tmp_path), fire, 21.0)
    header, _ = record.read_entry(path)
    assert fired == [_RUN] and header["fired"] == "resume-fire"
    assert "recovery_retired" not in header
    assert _notices(tmp_path) == []


def test_n1_a_resume_launcher_that_never_became_startable_retires_with_one_remedy(tmp_path):
    sid, path = _resume_mint_entry(tmp_path, with_script=False)

    def unexpected_fire(*args):
        pytest.fail("a launcher that does not exist is not fired")

    drain._fire_minted(str(tmp_path), unexpected_fire, 10.0 + drain._token_ttl() + 1.0)
    header, _ = record.read_entry(path)
    assert header["recovery_retired"] == drain.RESUME_LAUNCHER_UNSTARTED
    assert not os.path.exists(drain._retry_path(str(tmp_path), sid))
    notices = _notices(tmp_path)
    assert len(notices) == 1 and notices[0]["status"] == drain.RESUME_LAUNCHER_UNSTARTED
    assert len(notices[0]["remedies"]) == 1 and notices[0]["remedies"][0].startswith(f"dispatch.resume_paused {_RUN}")


def test_n1_a_halted_marker_not_yet_consumed_still_holds_the_resume_back(tmp_path):
    sid, path = _resume_mint_entry(tmp_path)
    (record_dir(tmp_path, _RUN) / "halted.json").write_text(json.dumps({"status": "halted", "sizing_rel": _SIZING}), encoding="utf-8")

    def unexpected_fire(*args):
        pytest.fail("a still-halted run is not fired by the drain")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    header, _ = record.read_entry(path)
    assert "fired" not in header and "recovery_retired" not in header


_ASK_RUN = "ask-20261104T150000-eeeeee"
_ASK_SIZING = "state/sizings/2026-11/s1.yaml"


def _ask_run_fixture(root, stage):
    """A live-token run for `_ASK_SIZING` (a launcher file beside its submission) at run-stage `stage`, and one spooled refire of that ask.

    The withdraw site exercised is `drain.run`'s `superseded by <run>` (by="drain")."""
    from coordinator_core.ops.dispatch_emit import run_token

    (root / _ASK_SIZING).parent.mkdir(parents=True, exist_ok=True)
    (root / _ASK_SIZING).write_text(json.dumps({"schema": "sizing-object"}), encoding="utf-8")
    run_dir = root / RUN_DIR_ROOT / _ASK_RUN
    run_dir.mkdir(parents=True)
    (run_dir / "submission.json").write_text(
        json.dumps({"run_id": _ASK_RUN, "session_id": "other", "tool_use_id": "zz", "sizing_rel": _ASK_SIZING}), encoding="utf-8"
    )
    (run_dir / "x.workflow.mjs").write_bytes(b"// launcher")
    old = 1.0e9
    os.utime(run_dir, (old, old))
    run_token.mint(root, _ASK_RUN, "scratch/warp/x.js", session_id="other", sizing_rel=_ASK_SIZING)
    write_run_stage_at(record_dir(root, _ASK_RUN), stage)
    payload = json.dumps({
        "tool_name": "Workflow", "session_id": "sess1", "tool_use_id": "tuRefire",
        "tool_input": {"name": "ask", "args": {"sizing": _ASK_SIZING}},
    }).encode()
    sid, created = record.spool_ask(str(root), payload, session_id="sess1", tool_use_id="tuRefire", reason="reach-budget-no-run")
    assert created
    return sid


class _Engine:
    """An evaluate stub that fails the test on any mint."""

    def __init__(self):
        self.calls = 0

    def __call__(self, payload):
        self.calls += 1
        raise AssertionError("the same ask already has a run; a second mint is a second run for one ask")


def test_n2_a_same_ask_run_still_at_minted_never_withdraws_the_entry_and_mints_no_second_run(tmp_path):
    sid = _ask_run_fixture(tmp_path, "minted")
    engine = _Engine()
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 0
    assert not os.path.exists(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.MINTED_SUFFIX))
    assert header["run_id"] == _ASK_RUN


def test_n2_a_same_ask_run_past_minted_still_withdraws_the_entry_as_superseded(tmp_path):
    sid = _ask_run_fixture(tmp_path, "staged")
    engine = _Engine()
    counts = drain.run(str(tmp_path), evaluate=engine)
    assert engine.calls == 0 and counts["withdrawn"] == 1
    header, _ = record.read_entry(record.entry_path(str(tmp_path), sid, record.WITHDRAWN_SUFFIX))
    assert header["superseded_by"] == _ASK_RUN


def test_an_unverifiable_halt_below_the_cap_keeps_its_backoff(tmp_path, monkeypatch):
    sid, path, _, _ = _same_halt_recovery_fixture(tmp_path, monkeypatch)
    _edit(tmp_path, sid, record.MINTED_SUFFIX, lambda h: {**h, "fire_attempts": drain.PREDECESSOR_HOLD_CAP - 2})

    def unexpected_fire(*args):
        pytest.fail("an unverifiable historical halt must not dispatch")

    drain._fire_minted(str(tmp_path), unexpected_fire, 20.0)
    header, _ = record.read_entry(path)
    assert header["recovery_wait"]["cause"].startswith("recovery_halt_unverified:")
    assert "recovery_retired" not in header and "recovery_launch_claim" not in header
    assert os.path.exists(drain._retry_path(str(tmp_path), sid))
    assert _notices(tmp_path) == []
