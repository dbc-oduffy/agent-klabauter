"""A positive host-gone witness outranks the Layer-2 recency window; every non-positive case keeps the recency verdict."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from coordinator_core.session import core
from coordinator_core.session import external_registry as registry
from coordinator_core.session import harness_registry, liveness

SID = "01a233f1-2520-73c1-b6c8-030ae61642da"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    sessions = tmp_path / "sessions"
    sdir = sessions / SID
    sdir.mkdir(parents=True)
    (sdir / "meta.json").write_text(json.dumps({"pid": "1", "last_activity": core.now_iso()}), encoding="utf-8")
    monkeypatch.setattr(core, "session_dir", lambda sid, cwd=None: str(sessions / sid))
    monkeypatch.setattr(harness_registry, "registry_dir", lambda: tmp_path / "no-harness")
    monkeypatch.setattr(liveness, "_registry_snapshot_cache", None, raising=False)
    rows = tmp_path / "settings" / "host-sessions" / "grok"
    rows.mkdir(parents=True)
    probes: list[tuple] = []
    state = {"alive": False}

    def probe(pid, *a, **k):
        probes.append((pid, k))
        return state["alive"]

    monkeypatch.setattr(core, "stable_pid_alive", probe)

    def write_row(**over) -> Path:
        row = {"schema_version": 1, "provider": "grok", "session_id": SID, "pid": 4242,
               "start_epoch": 1700000000.0, "cwd": str(tmp_path)}
        row.update(over)
        row = {k: v for k, v in row.items() if v is not _DROP}
        path = rows / f"{SID}.json"
        path.write_text(json.dumps(row), encoding="utf-8")
        return path

    return {"write_row": write_row, "state": state, "probes": probes, "sdir": sdir, "rows": rows}


_DROP = object()


def test_host_gone_true_for_dead_host_pid(world):
    world["write_row"]()
    assert registry.host_gone(SID) is True
    assert world["probes"][0][0] == 4242
    assert world["probes"][0][1] == {"stored_start_epoch": "1700000000"}


def test_host_gone_false_for_alive_host(world):
    world["write_row"]()
    world["state"]["alive"] = True
    assert registry.host_gone(SID) is False


def test_host_gone_false_for_absent_row(world):
    assert registry.host_gone(SID) is False
    assert world["probes"] == []


@pytest.mark.parametrize("over", [
    {"pid": 0}, {"pid": True}, {"pid": "4242"}, {"start_epoch": 0}, {"start_epoch": float("nan")},
    {"start_epoch": "x"}, {"schema_version": 2}, {"provider": "nope"}, {"session_id": "other"},
])
def test_host_gone_false_for_malformed_row(world, over):
    world["write_row"](**over)
    assert registry.host_gone(SID) is False
    assert world["probes"] == []


def test_host_gone_false_for_unparseable_row(world):
    (world["rows"] / f"{SID}.json").write_text("{not json", encoding="utf-8")
    assert registry.host_gone(SID) is False


def test_host_gone_false_for_ended_row(world):
    world["write_row"](ended_at=1700000001.0)
    assert registry.host_gone(SID) is False
    assert world["probes"] == []


def test_host_gone_false_when_probe_raises(world, monkeypatch):
    world["write_row"]()

    def boom(*a, **k):
        raise RuntimeError("psutil unavailable")

    monkeypatch.setattr(core, "stable_pid_alive", boom)
    assert registry.host_gone(SID) is False


def test_row_rewritten_on_resume_with_live_host_pid_is_not_gone(world, monkeypatch):
    world["write_row"]()
    assert registry.host_gone(SID) is True
    world["write_row"](pid=9999, start_epoch=1700000500.0)
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: pid == 9999)
    assert registry.host_gone(SID) is False


def test_decide_session_live_dead_host_inside_recency_window_is_dead(world):
    world["write_row"]()
    assert liveness._decide_session_live(SID) == (False, "host-gone", None)


def test_decide_session_live_alive_host_keeps_recency_verdict(world):
    world["write_row"]()
    world["state"]["alive"] = True
    live, basis, _ = liveness._decide_session_live(SID)
    assert live is True and basis != "host-gone"


def test_decide_session_live_absent_or_malformed_row_keeps_recency_verdict(world):
    assert liveness._decide_session_live(SID)[:2] == (True, "recency-window")
    world["write_row"](pid=0)
    assert liveness._decide_session_live(SID)[:2] == (True, "recency-window")


def test_decide_session_live_ended_row_is_superseded_not_host_gone(world):
    world["write_row"](ended_at=1700000001.0)
    assert liveness._decide_session_live(SID)[:2] == (False, "harness-registry-superseded")


def test_verdict_for_sdir_dead_host_agrees_with_claim_surface(world):
    world["write_row"]()
    verdict = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert verdict == (False, "host-gone", None)


def test_verdict_for_sdir_stable_pid_without_witness_dead_host(world):
    (world["sdir"] / "meta.json").write_text(
        json.dumps({"stable_pid": "7", "pid": "1", "last_activity": core.now_iso()}), encoding="utf-8")
    world["write_row"]()
    verdict = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert verdict == (False, "host-gone", None)


def test_verdict_for_sdir_alive_host_keeps_recency_basis(world):
    world["write_row"]()
    world["state"]["alive"] = True
    live, basis, elapsed = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert live is True and basis != "host-gone"


def _terminal_receipt(world, **over) -> None:
    row = {"pid": 5151, "start_epoch": 1700000000.0, "exit_code": 0, **over}
    assert registry.record_terminal_receipt(SID, **row) is True


def test_decide_session_live_terminal_receipt_dead_pid_is_dead(world):
    _terminal_receipt(world)
    assert liveness._decide_session_live(SID) == (False, "terminal-receipt", None)


def test_decide_session_live_terminal_receipt_alive_pid_keeps_recency(world):
    _terminal_receipt(world)
    world["state"]["alive"] = True
    live, basis, _ = liveness._decide_session_live(SID)
    assert live is True and basis != "terminal-receipt"


def test_decide_session_live_no_receipt_keeps_recency(world):
    assert liveness._decide_session_live(SID)[:2] == (True, "recency-window")


def test_decide_session_live_terminal_receipt_ended_row_stays_superseded(world):
    _terminal_receipt(world)
    world["write_row"](ended_at=1700000001.0)
    assert liveness._decide_session_live(SID)[:2] == (False, "harness-registry-superseded")


def test_decide_session_live_terminal_receipt_live_host_row_is_held(world, monkeypatch):
    _terminal_receipt(world)
    world["write_row"](pid=9999)
    monkeypatch.setattr(core, "stable_pid_alive", lambda pid, **k: pid == 9999)
    live, basis, _ = liveness._decide_session_live(SID)
    assert live is True and basis != "terminal-receipt"


def test_verdict_for_sdir_terminal_receipt_both_layer2_arms(world):
    _terminal_receipt(world)
    assert liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch()) == (False, "terminal-receipt", None)
    (world["sdir"] / "meta.json").write_text(
        json.dumps({"stable_pid": "7", "pid": "1", "last_activity": core.now_iso()}), encoding="utf-8")
    assert liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch()) == (False, "terminal-receipt", None)


def test_verdict_for_sdir_terminal_receipt_alive_keeps_recency(world):
    _terminal_receipt(world)
    world["state"]["alive"] = True
    live, basis, _ = liveness._verdict_for_sdir(SID, str(world["sdir"]), None, core.now_epoch())
    assert live is True and basis != "terminal-receipt"
