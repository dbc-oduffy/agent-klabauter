"""The watcher's GONE sweep re-homes a positively-dead EM's runs and tells the new owner."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest

from coordinator_core.group_em import watch
from coordinator_core.ops.dispatch_emit import dead_owner_rehome

pytestmark = pytest.mark.complete

REPO_ROOT = "/repo/root"
SHA = "a" * 40


@pytest.fixture(autouse=True)
def _quiet_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tick reads no real roster, snapshot, memory, load or goal board."""
    from coordinator_core.group_em import capacity_record, cpu_saturation, nomination

    monkeypatch.setattr(watch.read_pass, "box_wide_sessions", lambda: None)
    monkeypatch.setattr(watch.remote_roster, "publish_due", lambda *a, **k: False)
    monkeypatch.setattr(watch.read_pass, "read_remote_snapshot", lambda directory=None: {})
    monkeypatch.setattr(watch, "_memory_floor_mb", lambda: None)
    monkeypatch.setattr(watch, "_process_census", lambda: None)
    monkeypatch.setattr(watch, "_reap_orphans", lambda: [])
    monkeypatch.setattr(watch.box_load, "read_load5", lambda: None)
    monkeypatch.setattr(watch.box_load, "cpu_busy_pct", lambda prev, **k: (None, {}))
    monkeypatch.setattr(capacity_record, "saturated_boxes", lambda *a, **k: [])
    monkeypatch.setattr(
        cpu_saturation,
        "thresholds",
        lambda registry=None: {"busy_pct": 90.0, "ticks": 3, "proc_core_pct": 80.0, "protected": ()},
    )
    monkeypatch.setattr(nomination, "who_fleet", lambda *a, **k: None)
    watch._reset_network_holder()
    monkeypatch.setattr(watch, "_goal_board_flags", lambda now: None)
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: False)
    monkeypatch.setattr(watch, "_session_ended", lambda sid: False)


class _Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, reply: dict) -> None:
        self.calls: list[tuple] = []
        self.sent: list[tuple] = []

        def fake_rehome(repo_root, dead, *, candidates, dry_run=False):
            self.calls.append((str(repo_root), dead, list(candidates)))
            return reply

        monkeypatch.setattr(dead_owner_rehome, "rehome_dead_owner_runs", fake_rehome)
        monkeypatch.setattr(
            "coordinator_core.session.liveness.live_session_ids", lambda cwd=None: {"live-b", "live-a", "dead-1"}
        )
        from coordinator_core.group_em import box_send

        monkeypatch.setattr(box_send, "send", lambda box, to, text, **kw: self.sent.append((to, text, kw)) or {"sent": True})

    def poll(self, prev_parked: dict, prev_names: dict | None = None) -> tuple[list[str], dict]:
        emitted: list[str] = []
        now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        with mock.patch.object(watch.read_pass, "fetch_live_agents", return_value=[]), mock.patch.object(
            watch.read_pass, "enumerate_repo_peers", side_effect=lambda a, sid: a
        ):
            _parked, _decl, notes, _inbox = watch.poll_once(
                REPO_ROOT, "waker-1", prev_parked, now=now, emit=emitted.append,
                group_em_session_id="group-em-1", prev_names=prev_names,
            )
        return emitted, notes


def _entry(run_id: str, to: str = "group-em-1") -> dict:
    return {
        "run_id": run_id, "from": "dead-1", "to": to, "sha": SHA, "run_base_sha": None,
        "resume_stage": "executor", "next_action": {"call": "refire"},
    }


def test_pid_proven_dead_sid_is_rehomed_and_the_owner_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, {"ok": True, "rehomed": [_entry("run-1"), _entry("run-2")], "failed": []})
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: sid == "dead-1")
    emitted, notes = rig.poll({"dead-1": False}, {})
    assert f"REHOMED run=run-1 from=dead-1 to=group-em-1 sha={SHA}" in emitted
    assert f"REHOMED run=run-2 from=dead-1 to=group-em-1 sha={SHA}" in emitted
    assert rig.calls == [(str(Path(REPO_ROOT)), "dead-1", ["group-em-1", "live-a", "live-b"])]
    assert [to for to, _t, _k in rig.sent] == ["group-em-1", "group-em-1"]
    assert "next_action=" in rig.sent[0][1] and "run=run-1" in rig.sent[0][1]
    assert notes["dead-1"]["rehome_swept"] is True


def test_an_unregistered_external_sid_is_rehomed(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, {"ok": True, "rehomed": [_entry("run-9", "live-a")], "failed": []})
    monkeypatch.setattr(watch, "_session_ended", lambda sid: sid == "dead-1")
    emitted, _notes = rig.poll({"dead-1": False}, {})
    assert f"REHOMED run=run-9 from=dead-1 to=live-a sha={SHA}" in emitted
    assert rig.sent[0][0] == "live-a"


def test_an_absent_sid_without_a_death_witness_yields_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, {"ok": True, "rehomed": [_entry("run-1")], "failed": []})
    emitted, notes = rig.poll({"dead-1": False}, {"dead-1": {"absent_ticks": 1}})
    assert rig.calls == [] and rig.sent == []
    assert not any(line.startswith(("REHOMED", "REHOME-BLOCKED")) for line in emitted)
    assert "rehome_swept" not in notes.get("dead-1", {})


def test_a_tick_with_no_gone_sid_calls_nothing_and_spawns_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, {"ok": True, "rehomed": [_entry("run-1")], "failed": []})
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: True)
    spawns: list[tuple] = []
    monkeypatch.setattr("subprocess.Popen", lambda *a, **k: spawns.append(a) or (_ for _ in ()).throw(AssertionError("spawn")))
    emitted, _notes = rig.poll({}, {})
    assert rig.calls == [] and rig.sent == [] and spawns == []
    assert not any(line.startswith("REHOME") for line in emitted)


def test_no_live_owner_is_loud(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(
        monkeypatch,
        {"ok": False, "rehomed": [], "failed": [{"run_id": "run-1", "reason": "no-live-owner"}], "reason": "no-live-owner"},
    )
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: True)
    emitted, _notes = rig.poll({"dead-1": False}, {})
    assert "REHOME-BLOCKED from=dead-1 reason=no-live-owner" in emitted
    assert rig.sent == []
    assert "rehome_swept" not in _notes.get("dead-1", {})


def test_one_sweep_per_dead_sid(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, {"ok": True, "rehomed": [_entry("run-1")], "failed": []})
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: True)
    _emitted, notes = rig.poll({"dead-1": False}, {})
    assert len(rig.calls) == 1
    again, _ = rig.poll({"dead-1": False}, notes)
    assert len(rig.calls) == 1
    assert not any(line.startswith("REHOMED") for line in again)


def test_a_raising_rehome_never_escapes_the_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    _Rig(monkeypatch, {})

    def boom(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(dead_owner_rehome, "rehome_dead_owner_runs", boom)
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: True)
    rig = _Rig.__new__(_Rig)
    rig.calls, rig.sent = [], []
    emitted, _notes = _Rig.poll(rig, {"dead-1": False}, {})
    assert any(line.startswith("GONE") for line in emitted)


def test_a_persistent_refusal_is_emitted_once_until_the_reason_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    reply = {"ok": False, "rehomed": [], "failed": [{"run_id": "run-1", "reason": "no-live-owner"}], "reason": "no-live-owner"}
    rig = _Rig(monkeypatch, reply)
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: True)
    first, notes = rig.poll({"dead-1": False}, {})
    assert "REHOME-BLOCKED from=dead-1 reason=no-live-owner" in first
    assert notes["dead-1"]["rehome_blocked"]
    notes = {"dead-1": {"rehome_blocked": notes["dead-1"]["rehome_blocked"]}}
    second, notes2 = rig.poll({"dead-1": False}, notes)
    assert len(rig.calls) == 2
    assert not any(line.startswith("REHOME-BLOCKED") for line in second)
    assert notes2["dead-1"]["rehome_blocked"] == notes["dead-1"]["rehome_blocked"]
    reply.update(reason="x", failed=[{"run_id": "run-1", "reason": "lock-held"}])
    third, _ = rig.poll({"dead-1": False}, {"dead-1": {"rehome_blocked": notes2["dead-1"]["rehome_blocked"]}})
    assert "REHOME-BLOCKED from=dead-1 run=run-1 reason=lock-held" in third


def test_a_sid_gone_reported_earlier_is_rehomed_once_its_death_witness_arrives(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, {"ok": True, "rehomed": [_entry("run-1")], "failed": []})
    gone_at = datetime(2026, 12, 12, 11, 59, 0, tzinfo=timezone.utc).timestamp()
    tomb = {"dead-1": {"gone_reported": True, "gone_at": gone_at}}
    first, notes = rig.poll({}, tomb)
    assert rig.calls == [] and not any(line.startswith("REHOME") for line in first)
    assert notes["dead-1"]["gone_reported"] is True and "rehome_swept" not in notes["dead-1"]
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: sid == "dead-1")
    second, notes = rig.poll({}, notes)
    assert f"REHOMED run=run-1 from=dead-1 to=group-em-1 sha={SHA}" in second
    assert notes["dead-1"]["rehome_swept"] is True
    third, notes = rig.poll({}, notes)
    assert len(rig.calls) == 1 and not any(line.startswith("REHOME") for line in third)
    assert notes["dead-1"]["rehome_swept"] is True


def test_a_failed_owner_notice_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = _Rig(monkeypatch, {"ok": True, "rehomed": [_entry("run-1")], "failed": []})
    from coordinator_core.group_em import box_send

    def boom(*a, **k):
        raise OSError("down")

    monkeypatch.setattr(box_send, "send", boom)
    monkeypatch.setattr(watch, "_pid_proven_dead", lambda sid: True)
    emitted, _notes = rig.poll({"dead-1": False}, {})
    assert f"REHOMED run=run-1 from=dead-1 to=group-em-1 sha={SHA}" in emitted
    assert "REHOME-NOTICE-FAILED run=run-1 to=group-em-1 error=OSError" in emitted
