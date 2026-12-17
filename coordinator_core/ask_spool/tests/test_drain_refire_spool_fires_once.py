"""A spool-minted resume child is fired once through its parked launcher and its `refire-pending.json` is bound to that fire."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

from coordinator_core.ask_spool import drain, notice, record
from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr
from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT, record_dir

RUN = "warp-2026-12-17-resume-fixture-20261217T000000-aaaaaa"
SID = "a1b2c3d4e5f60718"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings-home"))
    monkeypatch.setattr(drain, "_gem_session", lambda: None)
    monkeypatch.setattr(drain, "_notify", lambda *a, **k: True)
    (tmp_path / ".git").mkdir(exist_ok=True)


def _resume_child(root: Path, *, stage: str | None = None, fire_id: str | None = None) -> tuple:
    """A minted spool entry over a run whose halt was consumed (`resumed`) and whose launcher is parked."""
    script = root / RUN_DIR_ROOT / f"resume-{RUN}-abc123.workflow.mjs"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_bytes(b"// resume launcher")
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    (rd / "halted.json").write_text(json.dumps({"status": "resumed", "halted": "ledger-check"}), encoding="utf-8")
    if stage:
        stage_rec = {"stage": stage}
        if fire_id:
            stage_rec["fire_id"] = fire_id
        (rd / "run-stage.json").write_text(json.dumps(stage_rec), encoding="utf-8")
    hrr.stage_refire_record(rd, script, "launcher", None, time.time())
    payload = json.dumps({"session_id": "sess1", "tool_input": {"name": "ask"}}).encode()
    header = {
        "spool_id": SID, "session_id": "sess1", "spooled_at": 1.0, "minted_at": time.time(), "minted_here": True,
        "run_id": RUN, "fire_attempts": 0,
    }
    path = record.entry_path(str(root), SID, record.MINTED_SUFFIX)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    drain._rewrite(path, header, payload)
    drain._owe_fire(str(root), SID, 0.0)
    return path, rd, script


def _fire_recorder(fire_id="fire-1"):
    calls: list = []

    def fire(root, run_id, *, script=None, expected=None):
        calls.append((run_id, Path(script).name if script else None, expected))
        return {"fire_id": fire_id, "state": "running"}

    return calls, fire


def _pending_lines(rd: Path) -> list:
    log = rd / hrr.REFIRE_LOG_FILE
    return [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []


def test_the_resume_child_is_fired_once_through_its_launcher_and_binds_refire_pending(tmp_path, monkeypatch):
    from coordinator_core import warp_live

    monkeypatch.setattr(warp_live, "run_has_no_runner", lambda *a, **k: False)  # the recorded fire hosts the run
    path, rd, script = _resume_child(tmp_path)
    calls, fire = _fire_recorder()
    drain._fire_minted(str(tmp_path), fire, time.time())
    drain._fire_minted(str(tmp_path), fire, time.time())
    assert calls == [(RUN, script.name, hashlib.sha256(script.read_bytes()).hexdigest())]
    header, _ = record.read_entry(path)
    assert header["fired"] == "fire-1"
    assert not (rd / hrr.REFIRE_PENDING_FILE).exists()
    (line,) = _pending_lines(rd)
    assert line["fire_id"] == "fire-1" and Path(line["script_path"]).name == script.name


def test_a_fire_that_already_hosts_the_child_is_adopted_and_nothing_is_fired(tmp_path):
    path, rd, script = _resume_child(tmp_path, stage="staged", fire_id="fire-sub")
    calls, fire = _fire_recorder()
    drain._fire_minted(str(tmp_path), fire, time.time())
    assert calls == []
    header, _ = record.read_entry(path)
    assert header["fired"] == "fire-sub"
    assert not (rd / hrr.REFIRE_PENDING_FILE).exists()
    assert [x["fire_id"] for x in _pending_lines(rd)] == ["fire-sub"]


def test_a_hosted_child_with_no_recorded_fire_id_is_never_stamped_fired(tmp_path):
    path, rd, _ = _resume_child(tmp_path, stage="staged")
    calls, fire = _fire_recorder()
    drain._fire_minted(str(tmp_path), fire, time.time())
    assert calls == []
    header, _ = record.read_entry(path)
    assert not header.get("fired") and header.get("fire_failed")
    assert (rd / hrr.REFIRE_PENDING_FILE).exists()


def test_a_failed_fire_keeps_fire_failed_and_leaves_the_launch_parked(tmp_path):
    path, rd, _ = _resume_child(tmp_path)

    def fire(root, run_id, *, script=None, expected=None):
        raise RuntimeError("boom")

    drain._fire_minted(str(tmp_path), fire, time.time())
    header, _ = record.read_entry(path)
    assert not header.get("fired") and "boom" in header["fire_failed"]
    assert (rd / hrr.REFIRE_PENDING_FILE).exists() and _pending_lines(rd) == []


def test_a_fire_with_no_fire_id_is_not_stamped_fired(tmp_path):
    path, rd, _ = _resume_child(tmp_path)
    drain._fire_minted(str(tmp_path), lambda root, run_id, *, script=None, expected=None: {"state": "running"}, time.time())
    header, _ = record.read_entry(path)
    assert not header.get("fired") and header.get("fire_failed")
    assert (rd / hrr.REFIRE_PENDING_FILE).exists()


def test_the_notice_names_the_parked_launcher_never_a_minted_run_start(tmp_path):
    _, rd, script = _resume_child(tmp_path)
    call = notice._start_call(str(tmp_path), RUN)
    assert call == "Workflow({scriptPath: %s})" % json.dumps(script.as_posix())
    route = notice._start_route(str(tmp_path), RUN)
    assert "minted_run" not in route and script.name in route


def test_a_run_whose_halt_is_not_consumed_keeps_the_minted_run_start_route(tmp_path):
    other = "ask-20261217T000000-bbbbbb"
    (tmp_path / RUN_DIR_ROOT).mkdir(parents=True)
    (tmp_path / RUN_DIR_ROOT / f"{other}.workflow.mjs").write_text("// s", encoding="utf-8")
    assert notice.resume_launcher(str(tmp_path), other) is None
    assert "dispatch.minted_run" in notice._start_call(str(tmp_path), other)


def _resumed_recovery(root: Path) -> tuple:
    rd = record_dir(root, RUN)
    rd.mkdir(parents=True, exist_ok=True)
    marker = rd / "halted.json"
    marker.write_text(json.dumps({"status": "resumed", "halted": "ledger-check"}), encoding="utf-8")
    return marker, {"run_id": RUN, "minted_at": 10.0}


def test_a_recovery_the_drain_minted_verifies_against_the_resumed_marker_it_wrote(tmp_path):
    marker, header = _resumed_recovery(tmp_path)
    header["recovery_resumed_sha256"] = drain._resumed_marker_digest(tmp_path, RUN)
    assert header["recovery_resumed_sha256"] == hashlib.sha256(marker.read_bytes()).hexdigest()
    assert drain._same_handle_halt_refusal(tmp_path, header, {}, tmp_path / "x.mjs") is None


def test_a_resumed_marker_without_the_mint_witness_or_changed_since_stays_unverified(tmp_path):
    marker, header = _resumed_recovery(tmp_path)
    assert drain._same_handle_halt_refusal(tmp_path, header, {}, tmp_path / "x.mjs") == "recovery_halt_unverified"
    header["recovery_resumed_sha256"] = drain._resumed_marker_digest(tmp_path, RUN)
    marker.write_text(json.dumps({"status": "resumed", "halted": "other"}), encoding="utf-8")
    assert drain._same_handle_halt_refusal(tmp_path, header, {}, tmp_path / "x.mjs") == "recovery_halt_unverified"
