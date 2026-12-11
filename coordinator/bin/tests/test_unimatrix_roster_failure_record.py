"""Pins the roster-failure record: written on a failed fetch, kept stable across retries, cleared on success or stop."""
import importlib.util
import json
import os
import subprocess
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def load():
    spec = importlib.util.spec_from_file_location("unimatrix_roster_rf", BIN / "unimatrix-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Stop(Exception):
    pass


def state_file(tmp_path):
    return tmp_path / "home" / "unimatrix" / "roster-state" / "example-fleet-pro.json"


def drive(mod, monkeypatch, tmp_path, outcomes):
    """Run main() over `outcomes` (an exception to raise or a list to return, one per fetch); returns the record
    (or None) as seen after each poll, then the loop is stopped."""
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(mod, "inbound_names", lambda: set())
    monkeypatch.setattr(mod, "link_probe", lambda *a, **k: (True, ""))
    monkeypatch.setattr(mod, "reconcile_mirrors", lambda *a, **k: None)
    monkeypatch.setattr(mod, "far_rows", lambda *a, **k: [])
    monkeypatch.setattr(mod, "far_inventory", lambda *a, **k: {})
    monkeypatch.setattr(mod, "reap_orphaned_mirrors", lambda *a, **k: None)
    monkeypatch.setattr(mod, "reap_unbacked_agy_faces", lambda *a, **k: None)
    clock = {"t": 1000.0}
    monkeypatch.setattr(mod, "_now", lambda: clock["t"])
    seq = iter(outcomes)

    def fetch(*a, **k):
        o = next(seq)
        if isinstance(o, BaseException):
            raise o
        return o

    monkeypatch.setattr(mod, "fetch_roster", fetch)
    seen = []

    def sleep(_):
        clock["t"] += 10000.0
        path = state_file(tmp_path)
        seen.append(json.loads(path.read_text(encoding="utf-8")) if path.exists() else None)
        if len(seen) >= len(outcomes):
            raise Stop

    monkeypatch.setattr(mod.time, "sleep", sleep)
    monkeypatch.setattr(mod, "wait_or_stop", lambda seconds, own_start, sleep=sleep: sleep(seconds) or False)
    with pytest.raises(Stop):
        mod.main([str(tmp_path / "roster.log"), "--remote", "example-fleet-pro", "--key", "k"])
    return seen


def test_refused_roster_rc_255_writes_the_record(monkeypatch, tmp_path):
    mod = load()
    seen = drive(mod, monkeypatch, tmp_path, [mod.RosterRefused(255, "Permission denied")])
    rec = seen[0]
    assert (rec["alias"], rec["box"], rec["verb"], rec["rc"]) == ("example-fleet-pro", "example-fleet-pro", "roster", 255)
    assert rec["reason"] == "Permission denied" and rec["since"].endswith("Z") and rec["pid"] == os.getpid()


def test_success_removes_the_record(monkeypatch, tmp_path):
    mod = load()
    seen = drive(mod, monkeypatch, tmp_path, [mod.RosterRefused(255, "x"), []])
    assert seen[0] is not None and seen[1] is None


def test_stopping_the_supervisor_removes_the_record(monkeypatch, tmp_path):
    mod = load()
    drive(mod, monkeypatch, tmp_path, [mod.RosterRefused(255, "x")])
    assert not state_file(tmp_path).exists()


def test_a_non_rc_error_records_a_null_rc(monkeypatch, tmp_path):
    mod = load()
    seen = drive(mod, monkeypatch, tmp_path, [subprocess.TimeoutExpired("ssh", 20)])
    assert seen[0]["rc"] is None and "timed out" in seen[0]["reason"]


def test_refused_is_an_oserror_that_reads_as_a_reset_and_keeps_its_text():
    mod = load()
    ex = mod.RosterRefused(255, "Permission denied")
    assert isinstance(ex, OSError) and mod._is_reset(ex) and str(ex) == "roster rc=255: Permission denied"
    assert (ex.verb, ex.rc) == ("roster", 255)


def test_repeat_failure_keeps_since_and_skips_the_write(monkeypatch, tmp_path):
    mod = load()
    path = mod.roster_state_path("example-fleet-pro", tmp_path)
    ex = mod.RosterRefused(255, "denied")
    mod.note_roster_failure("example-fleet-pro", ex, print, path)
    first = json.loads(path.read_text(encoding="utf-8"))
    first["since"] = "2026-01-01T00:00:00Z"
    path.write_text(json.dumps(first), encoding="utf-8")
    writes = []
    monkeypatch.setattr(mod, "write_json_atomic", lambda p, d: writes.append(d))
    mod.note_roster_failure("example-fleet-pro", ex, print, path)
    assert writes == []
    mod.note_roster_failure("example-fleet-pro", mod.RosterRefused(1, "other"), print, path)
    assert writes[0]["rc"] == 1 and writes[0]["since"] != "2026-01-01T00:00:00Z"


def test_unchanged_rc_and_reason_from_a_new_writer_keeps_since(monkeypatch, tmp_path):
    mod = load()
    path = mod.roster_state_path("example-fleet-pro", tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"alias": "example-fleet-pro", "box": "example-fleet-pro", "verb": "roster", "rc": 255,
                                "reason": "denied", "since": "2026-01-01T00:00:00Z", "pid": 1}), encoding="utf-8")
    mod.note_roster_failure("example-fleet-pro", mod.RosterRefused(255, "denied"), print, path)
    rec = json.loads(path.read_text(encoding="utf-8"))
    assert rec["since"] == "2026-01-01T00:00:00Z" and rec["pid"] == os.getpid()


def test_a_failed_record_write_is_logged_not_raised(monkeypatch, tmp_path):
    mod = load()

    def boom(p, d):
        raise OSError("disk full")

    monkeypatch.setattr(mod, "write_json_atomic", boom)
    said = []
    mod.note_roster_failure("example-fleet-pro", mod.RosterRefused(255, "x"), said.append, mod.roster_state_path("example-fleet-pro", tmp_path))
    assert said == ["roster-state write failed: disk full"]


def test_read_skips_unreadable_malformed_and_dead_writer_records(monkeypatch, tmp_path):
    mod = load()
    d = mod.roster_state_path("x", tmp_path).parent
    d.mkdir(parents=True)
    good = {"alias": "a", "box": "a", "verb": "roster", "rc": 255, "reason": "r", "since": "s", "pid": os.getpid()}
    (d / "a.json").write_text(json.dumps(good), encoding="utf-8")
    (d / "bad.json").write_text("{not json", encoding="utf-8")
    (d / "list.json").write_text("[]", encoding="utf-8")
    (d / "nobox.json").write_text(json.dumps({"alias": "n"}), encoding="utf-8")
    (d / "dead.json").write_text(json.dumps({**good, "alias": "dead", "pid": 2 ** 22 + 12345}), encoding="utf-8")
    (d / "nopid.json").write_text(json.dumps({**good, "alias": "nopid", "pid": None}), encoding="utf-8")
    monkeypatch.setattr(mod, "pid_alive", lambda pid: pid == os.getpid())
    assert [r["alias"] for r in mod.read_roster_failures(tmp_path)] == ["a", "nopid"]


def test_read_with_no_directory_is_empty(tmp_path):
    assert load().read_roster_failures(tmp_path) == []


def test_state_path_sanitises_the_alias(tmp_path):
    mod = load()
    p = mod.roster_state_path("we/ird alias", tmp_path)
    assert p == tmp_path / "unimatrix" / "roster-state" / "we_ird_alias.json"
