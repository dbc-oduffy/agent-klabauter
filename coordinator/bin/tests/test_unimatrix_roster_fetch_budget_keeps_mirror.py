"""The far roster fetch budget outlasts the link's real round trip, and a failed fetch keeps the last-known mirror."""
import importlib.util
import json
import os
import subprocess
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
REMOTE = "example-operator@192.168.0.174"
FAR_SOCK = "/tmp/cc-socks/cc-msg-086bf13a2ac11a310327603bcc2288c5.sock"
ROUND_TRIP_SECONDS = 7
ROW = {"name": "far-session", "macSocketPath": FAR_SOCK}


def _load():
    spec = importlib.util.spec_from_file_location("unimatrix_roster_budget", BIN / "unimatrix-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mod = _load()
    sess = tmp_path / "sessions"
    sess.mkdir()
    monkeypatch.setattr(mod, "sessions_dir", lambda: str(sess))
    socks = tmp_path / "socks"
    socks.mkdir()
    monkeypatch.setattr(mod, "LOOPBACK_SOCKS", str(socks))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(mod, "tree_kill_many", lambda pids: None)
    monkeypatch.setattr(mod, "_signal_pid", lambda pid, sig: None)
    mod.sess = sess
    return mod


class _Mux:
    """A far channel whose `roster` verb takes `ROUND_TRIP_SECONDS`: a run budget below that raises, as subprocess does."""

    def __init__(self, extra) -> None:
        self.extra = extra

    def run(self, verb, timeout):
        if ROUND_TRIP_SECONDS > timeout:
            raise subprocess.TimeoutExpired(verb, timeout)
        return subprocess.CompletedProcess(verb, 0, stdout=(json.dumps(ROW) + "\n").encode(), stderr=b"")


def _stub_link(roster, monkeypatch, seen):
    class Mux:
        @staticmethod
        def for_remote(remote, key, direct, mux_options, extra, peer=None):
            seen.append(extra)
            return _Mux(extra)

    monkeypatch.setattr(roster, "ensure_key_loaded", lambda key: None)
    monkeypatch.setattr(roster, "pick_remote", lambda remote, tunnel, key=None: remote)
    monkeypatch.setattr(roster, "_box_mux", lambda: Mux)


def test_fetch_succeeds_when_the_round_trip_is_seven_seconds(roster, monkeypatch) -> None:
    seen = []
    _stub_link(roster, monkeypatch, seen)
    assert roster._roster_once(REMOTE, "k", None) == [ROW]
    assert f"ConnectTimeout={roster.ROSTER_CONNECT_TIMEOUT_SECONDS}" in seen[0]
    assert roster.ROSTER_CONNECT_TIMEOUT_SECONDS > 5
    assert roster.ROSTER_RUN_TIMEOUT_SECONDS > ROUND_TRIP_SECONDS


def test_the_old_twenty_second_budget_is_not_the_floor_a_seven_second_trip_needs(roster, monkeypatch) -> None:
    """Both sides: a budget under the round trip fails, the module's budget does not."""
    _stub_link(roster, monkeypatch, [])
    monkeypatch.setattr(roster, "ROSTER_RUN_TIMEOUT_SECONDS", ROUND_TRIP_SECONDS - 1)
    with pytest.raises(subprocess.TimeoutExpired):
        roster._roster_once(REMOTE, "k", None)


def _mirror(roster, pid, name, age_seconds):
    row = {"pid": pid, "name": name, "vendor": "codex", "status": "idle", "macSocketPath": FAR_SOCK,
           "unimatrixRemote": REMOTE, "procStart": roster.proc_start(pid) if pid == os.getpid() else "gone",
           roster.FAR_SEEN_FIELD: int((time.time() - age_seconds) * 1000),
           "unimatrixRosterPid": os.getpid(), "unimatrixRosterProcStart": roster.proc_start(os.getpid())}
    (roster.sess / f"{pid}.json").write_text(json.dumps(row), encoding="utf-8")
    return row


def _names(roster):
    return sorted(json.loads(p.read_text())["name"] for p in roster.sess.glob("*.json"))


def _poll_with_failing_fetch(roster, monkeypatch, tmp_path, ex):
    class Stop(Exception):
        pass

    def fail(*a, **k):
        raise ex

    def stop(_):
        raise Stop

    monkeypatch.setattr(roster, "fetch_roster", fail)
    monkeypatch.setattr(roster, "inbound_names", lambda: set())
    monkeypatch.setattr(roster.time, "sleep", stop)
    with pytest.raises(Stop):
        roster.main([str(tmp_path / "roster.log"), "--remote", REMOTE, "--key", "k"])


def test_a_timed_out_fetch_keeps_the_last_known_mirror_resolvable(roster, monkeypatch, tmp_path) -> None:
    row = _mirror(roster, os.getpid(), "far-session", age_seconds=10 * 60)
    assert not roster.mirror_unbacked(row) and roster.entry_listed(row)
    _poll_with_failing_fetch(roster, monkeypatch, tmp_path, subprocess.TimeoutExpired("roster", 30))
    assert _names(roster) == ["far-session"]


def test_a_mirror_past_the_last_known_window_is_still_reaped(roster, monkeypatch, tmp_path) -> None:
    row = _mirror(roster, 999982, "gone-session", age_seconds=roster.FAR_SEEN_MAX_AGE_SECONDS + 60)
    assert roster.mirror_unbacked(row)
    _poll_with_failing_fetch(roster, monkeypatch, tmp_path, subprocess.TimeoutExpired("roster", 30))
    assert _names(roster) == []
