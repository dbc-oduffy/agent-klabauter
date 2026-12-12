"""Tests for coordinator_core.group_em.admission_post; every case writes under tmp_path only."""

from __future__ import annotations

import json
import os

from coordinator_core.group_em import admission_post, nomination
from pathlib import Path
import pytest


def _holder(monkeypatch, record) -> None:
    monkeypatch.setattr(nomination, "box_holder", lambda directory=None, now=None: record)


def _lines(tmp_path):
    p = admission_post.admission_path(tmp_path)
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines()]


def test_start_appends_one_line_with_live_pid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    r = admission_post.post("start", "s1", [os.getpid()], run="probe", directory=tmp_path, now=5.0)
    assert r["posted"] and r["pids"] == [os.getpid()]
    (line,) = _lines(tmp_path)
    assert line["phase"] == "START" and line["session_id"] == "s1"
    assert line["run"] == "probe" and line["holder_session"] == "gem" and line["ts"] == 5.0


_REMOTE = {"session_id": "remote-gem", "peer_name": "group-em-56", "live": True, "remote": True}


def test_start_stamps_the_remote_live_gem_over_a_stale_local_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "stale-local", "live": False})
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None, local_id=None: dict(_REMOTE))
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["posted"] and r["holder_live"] is True
    (line,) = _lines(tmp_path)
    assert line["holder_session"] == "remote-gem"


def test_start_keeps_the_stale_local_holder_when_no_live_gem_is_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "stale-local", "live": False})
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None, local_id=None: None)
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["posted"] and r["holder_live"] is False
    (line,) = _lines(tmp_path)
    assert line["holder_session"] == "stale-local"


def test_remote_gem_satisfies_require_holder_when_no_local_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, None)
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None, local_id=None: dict(_REMOTE))
    assert admission_post.post("START", "s1", [], directory=tmp_path)["posted"] is True


def test_end_appends_second_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    admission_post.post("END", "s1", [os.getpid()], directory=tmp_path)
    assert [x["phase"] for x in _lines(tmp_path)] == ["START", "END"]


def test_dead_pid_never_reported_live(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    monkeypatch.setattr(
        admission_post.session_registry, "pid_alive", lambda pid: pid == 111
    )
    r = admission_post.post("START", "s1", [111, 222, "x"], directory=tmp_path)
    assert r["pids"] == [111] and r["dead_pids"] == [222]
    (line,) = _lines(tmp_path)
    assert line["pids"] == [111] and line["dead_pids"] == [222]


def _no_fleet(monkeypatch) -> None:
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None, local_id=None: None)


def test_request_with_no_holder_keeps_plain_denial_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, None)
    _no_fleet(monkeypatch)
    r = admission_post.post("REQUEST", "s1", [os.getpid()], directory=tmp_path, declared_peak_mb=512)
    assert r == {"posted": False, "reason": "no_box_holder"}
    assert not (tmp_path / "box").exists()


@pytest.mark.parametrize("phase", ["START", "END"])
def test_no_holder_spools_and_reports_degraded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    _holder(monkeypatch, None)
    _no_fleet(monkeypatch)
    r = admission_post.post(phase, "s1", [os.getpid()], run="r", directory=tmp_path, now=7.0)
    assert r["posted"] is False and r["delivered"] is False
    assert r["spooled"] is True and r["degraded"] is True
    assert r["reason"] == "no_box_holder" and "spool_error" not in r
    assert r["holder_live"] is False and r["phase"] == phase and r["pids"] == [os.getpid()]
    spool = tmp_path / "box" / "admission-spool.jsonl"
    assert r["path"] == str(spool)
    (line,) = [json.loads(x) for x in spool.read_text(encoding="utf-8").splitlines()]
    assert line["phase"] == phase and line["holder_session"] is None and line["ts"] == 7.0
    assert not admission_post.admission_path(tmp_path).exists()


def test_spool_failure_reports_not_spooled_and_never_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from coordinator_core.group_em import admission_spool

    _holder(monkeypatch, None)
    _no_fleet(monkeypatch)
    monkeypatch.setattr(admission_spool, "spool_line", lambda line, directory=None: "write_failed:OSError:disk")
    r = admission_post.post("START", "s1", [], directory=tmp_path)
    assert r["spooled"] is False and r["degraded"] is True and r["delivered"] is False
    assert r["spool_error"] == "write_failed:OSError:disk" and r["reason"] == "no_box_holder"


def test_record_undelivered_marks_degraded_and_spooled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _holder(monkeypatch, None)
    _no_fleet(monkeypatch)
    posted = admission_post.post("START", "s1", [], directory=tmp_path)
    admission_post.record_undelivered(tmp_path, posted)
    rec = json.loads((tmp_path / "admission-undelivered.json").read_text(encoding="utf-8"))
    assert rec["degraded"] is True and rec["spooled"] is True and rec["phase"] == "START"
    assert "START degraded (spooled), run proceeds: no_box_holder" in capsys.readouterr().err


def test_record_undelivered_plain_failure_is_not_degraded(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    admission_post.record_undelivered(tmp_path, {"phase": "START", "reason": "short_write", "path": "p"})
    rec = json.loads((tmp_path / "admission-undelivered.json").read_text(encoding="utf-8"))
    assert rec["degraded"] is False and rec["spooled"] is False
    assert "START undelivered, run proceeds: short_write" in capsys.readouterr().err


def test_record_undelivered_not_spooled_wording(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    admission_post.record_undelivered(tmp_path, {"phase": "END", "reason": "no_box_holder", "degraded": True, "spooled": False})
    assert "END degraded (not spooled), run proceeds: no_box_holder" in capsys.readouterr().err


class _DeniedPath:
    def read_bytes(self) -> bytes:
        raise PermissionError(13, "Access is denied")


def test_sandbox_denied_holder_record_names_the_denial(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, None)
    monkeypatch.setattr(nomination, "fleet_holder", lambda directory=None, now=None, local_id=None: None)
    monkeypatch.setattr(nomination, "_box_record_path", lambda directory=None: _DeniedPath())
    r = admission_post.post("START", "s1", [], directory=tmp_path)
    assert r["posted"] is False
    assert r["reason"].startswith("box_holder_denied:PermissionError")
    assert not (tmp_path / "box").exists()


def test_holderless_start_written_when_holder_not_required(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, None)
    r = admission_post.post(
        "START", "s1", [os.getpid()], run="r", directory=tmp_path, require_holder=False
    )
    assert r["posted"] and r["holder_live"] is False
    (line,) = _lines(tmp_path)
    assert line["phase"] == "START" and line["holder_session"] is None


def test_bad_phase_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    r = admission_post.post("PAUSE", "s1", [], directory=tmp_path)
    assert r == {"posted": False, "reason": "bad_phase"}
    assert not admission_post.admission_path(tmp_path).exists()


def test_success_reply_reports_delivered_and_keeps_keys(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["delivered"] is True and "reason" not in r
    for key in ("posted", "path", "phase", "pids", "dead_pids", "holder_live"):
        assert key in r


def test_short_write_reports_not_delivered_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, d: real(fd, d[: len(d) // 2]))
    r = admission_post.post("START", "s1", [], directory=tmp_path)
    assert r["delivered"] is False and r["posted"] is False and r["reason"] == "short_write"
    assert "NOT delivered" in capsys.readouterr().err


def test_write_oserror_reports_not_delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})

    def boom(fd, d):
        raise OSError("disk full")

    monkeypatch.setattr(os, "write", boom)
    r = admission_post.post("START", "s1", [], directory=tmp_path)
    assert r["delivered"] is False and r["reason"].startswith("write_failed")


def test_line_absent_at_path_reports_not_delivered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    real = os.write

    def write_elsewhere(fd, d) -> int:
        real(fd, d)
        admission_post.admission_path(tmp_path).write_bytes(b"")
        return len(d)

    monkeypatch.setattr(os, "write", write_elsewhere)
    r = admission_post.post("START", "s1", [], directory=tmp_path)
    assert r["delivered"] is False and r["reason"] == "not_found_at_path"


def test_start_with_declared_peak_carries_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    admission_post.post("START", "s1", [], directory=tmp_path, declared_peak_mb=2048)
    (line,) = _lines(tmp_path)
    assert line["declared_peak_mb"] == 2048.0


def test_start_without_peak_and_end_omit_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    admission_post.post("START", "s1", [], directory=tmp_path)
    admission_post.post("END", "s1", [], directory=tmp_path, declared_peak_mb=2048)
    assert all("declared_peak_mb" not in x for x in _lines(tmp_path))


def test_start_echoes_slot_id_and_other_phases_and_bad_values_omit_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    admission_post.post("START", "s1", [], directory=tmp_path, slot_id="slot-abc")
    admission_post.post("END", "s1", [], directory=tmp_path, slot_id="slot-abc")
    admission_post.post("START", "s1", [], directory=tmp_path, slot_id=7)
    admission_post.post("START", "s1", [], directory=tmp_path)
    start, end, bad, absent = _lines(tmp_path)
    assert start["slot_id"] == "slot-abc"
    assert "slot_id" not in end and "slot_id" not in bad and "slot_id" not in absent


def test_invalid_peak_is_dropped_but_line_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    for bad in (-1, float("nan"), float("inf"), True, "5", admission_post.MAX_PEAK_MB * 2):
        admission_post.post("START", "s1", [], directory=tmp_path, declared_peak_mb=bad)
    lines = _lines(tmp_path)
    assert len(lines) == 6 and all("declared_peak_mb" not in x for x in lines)


def test_oversize_note_and_pid_list_are_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    monkeypatch.setattr(admission_post.session_registry, "pid_alive", lambda pid: True)
    n = admission_post.MAX_PIDS + 10
    admission_post.post("START", "s1", range(1, n), note="x" * 5000, directory=tmp_path)
    (line,) = _lines(tmp_path)
    assert len(line["note"]) == admission_post.MAX_TEXT
    assert len(line["pids"]) == admission_post.MAX_PIDS


def test_request_carries_declared_peak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    r = admission_post.post("request", "s1", run="r", directory=tmp_path, declared_peak_mb=4096)
    assert r["posted"] and r["phase"] == "REQUEST"
    (line,) = _lines(tmp_path)
    assert line["phase"] == "REQUEST" and line["declared_peak_mb"] == 4096.0


def test_request_without_valid_peak_refused_and_writes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    for bad in (None, -1, True, "x", float("nan"), admission_post.MAX_PEAK_MB + 1):
        r = admission_post.post("REQUEST", "s1", directory=tmp_path, declared_peak_mb=bad)
        assert r == {"posted": False, "reason": "bad_peak"}
    assert not (tmp_path / "box").exists()


def test_start_and_end_unchanged_without_peak(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    assert admission_post.post("START", "s1", directory=tmp_path)["posted"]
    assert admission_post.post("END", "s1", directory=tmp_path, declared_peak_mb=5)["posted"]
    start, end = _lines(tmp_path)
    assert "declared_peak_mb" not in start and "declared_peak_mb" not in end


def _group_em_dir(home):
    d = home / "state" / "group-em"
    d.mkdir(parents=True)
    return d


def test_line_carries_box_id_of_the_home_the_directory_resolves_under(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    stamped = _group_em_dir(tmp_path / "second")
    (stamped / "box.json").write_text('{"box_id": "box-abc12345"}', encoding="utf-8")
    unstamped = _group_em_dir(tmp_path / "first")
    assert admission_post.post("START", "s1", directory=stamped)["posted"]
    assert admission_post.post("START", "s1", directory=unstamped)["posted"]
    (a,) = _lines(stamped)
    (b,) = _lines(unstamped)
    assert a["box_id"] == "box-abc12345"
    assert b["box_id"] == "local"


def _write_box_state(directory: Path, box: dict | None, repo: dict | None = None) -> None:
    (directory / "box").mkdir(parents=True, exist_ok=True)
    if box is not None:
        (directory / "box" / "holder.json").write_text(json.dumps(box), encoding="utf-8")
    if repo is not None:
        (directory / "repo-record.json").write_text(json.dumps(repo), encoding="utf-8")


def _real_holder_reads(monkeypatch, status_by_sid: dict, live_sids: set) -> None:
    monkeypatch.setattr(nomination, "entry_status",
                        lambda record, now=None, directory=None: {"status": status_by_sid[record["session_id"]]})
    monkeypatch.setattr(nomination, "session_live", lambda sid: sid in live_sids)
    monkeypatch.setattr(nomination._liveness, "_cached_registry_lookup", lambda sid: None)
    monkeypatch.setattr(nomination.box_registry, "local_box_id", lambda *a, **k: "local")


_BOX = {"session_id": "gem-box", "repo_root": "/r", "nominated_at": "2026-12-08T00:00:00+00:00"}
_REPO = {"session_id": "gem-repo", "repo_root": "/r2", "nominated_at": "2026-12-08T01:00:00+00:00"}


@pytest.mark.xfail(strict=True, reason="mechanism (b) pending-box-record: a pending box record reads as holderless "
                   "although a verified live per-repo record exists; C3 owns the fix")
def test_start_delivers_when_box_record_is_pending_but_a_verified_live_holder_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_box_state(tmp_path, _BOX, _REPO)
    _real_holder_reads(monkeypatch, {"gem-box": "pending", "gem-repo": "verified"}, {"gem-box", "gem-repo"})
    monkeypatch.setattr(nomination.remote_roster, "read_snapshot", lambda *a, **k: {})
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["posted"] is True and r.get("reason") != "no_box_holder"


def test_start_delivers_when_box_record_is_rejected_and_a_verified_live_repo_holder_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_box_state(tmp_path, _BOX, _REPO)
    _real_holder_reads(monkeypatch, {"gem-box": "rejected", "gem-repo": "verified"}, {"gem-repo"})
    monkeypatch.setattr(nomination.remote_roster, "read_snapshot", lambda *a, **k: {})
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["posted"] is True and r["holder_live"] is True
    assert _lines(tmp_path)[0]["holder_session"] == "gem-repo"


def test_start_delivers_to_a_verified_but_not_live_box_holder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_box_state(tmp_path, _BOX)
    _real_holder_reads(monkeypatch, {"gem-box": "verified"}, set())
    monkeypatch.setattr(nomination.remote_roster, "read_snapshot", lambda *a, **k: {})
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["posted"] is True and r["holder_live"] is False


@pytest.mark.xfail(strict=True, reason="mechanism (b) stale-remote-roster: a stale or unreachable remote snapshot "
                   "hides a live Group EM and a pending local box record leaves no holder; C3 owns the fix")
def test_start_delivers_when_remote_roster_is_stale_and_local_box_record_is_pending(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_box_state(tmp_path, _BOX, _REPO)
    _real_holder_reads(monkeypatch, {"gem-box": "pending", "gem-repo": "verified"}, {"gem-repo"})
    monkeypatch.setattr(nomination.remote_roster, "read_snapshot",
                        lambda *a, **k: {"box-x": {"reachable": False, "sessions": [{"session_id": "r", "name": "group-em-1"}]}})
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["posted"] is True and r.get("reason") != "no_box_holder"


def test_holderless_box_with_a_stale_remote_roster_still_spools_degraded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_box_state(tmp_path, None)
    _real_holder_reads(monkeypatch, {}, set())
    monkeypatch.setattr(nomination.remote_roster, "read_snapshot",
                        lambda *a, **k: {"box-x": {"reachable": False, "sessions": [{"session_id": "r", "name": "group-em-1"}]}})
    r = admission_post.post("START", "s1", [os.getpid()], directory=tmp_path)
    assert r["degraded"] is True and r["reason"] == "no_box_holder" and r["spooled"] is True


def test_request_start_end_carry_headless_and_render_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    admission_post.post("REQUEST", "s1", directory=tmp_path, declared_peak_mb=32, headless=False, render_reason="screenshot")
    admission_post.post("START", "s1", directory=tmp_path, headless=False, render_reason="screenshot")
    admission_post.post("END", "s1", directory=tmp_path, headless=False, render_reason="screenshot")
    lines = _lines(tmp_path)
    assert [line["phase"] for line in lines] == ["REQUEST", "START", "END"]
    assert all(line["headless"] is False and line["render_reason"] == "screenshot" for line in lines)


def test_unset_headless_and_blank_reason_omit_the_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _holder(monkeypatch, {"session_id": "gem", "live": True})
    admission_post.post("START", "s1", directory=tmp_path, headless=None, render_reason="  ")
    (line,) = _lines(tmp_path)
    assert "headless" not in line and "render_reason" not in line
