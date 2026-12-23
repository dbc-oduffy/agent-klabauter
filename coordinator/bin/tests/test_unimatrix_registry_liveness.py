"""peer_gone: positive-witness verdicts for router- and relay-written sessions-registry records."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN_DIR = Path(__file__).resolve().parents[1]
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

from _unimatrix import proc, registry_liveness as rl  # noqa: E402
from _unimatrix.paths import local_box  # noqa: E402

ROUTER = os.getpid()
ROUTERS = {ROUTER}
SELF_START = proc.proc_start(os.getpid())


@pytest.fixture(autouse=True)
def settings_home(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(scope="module")
def dead_pid():
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def _proxy(vendor, **extra):
    return {"pid": ROUTER, "sessionId": f"peer-x-{ROUTER}", "name": "x", "vendor": vendor,
            "unimatrixRouterPid": ROUTER, "unimatrixRouterStart": SELF_START,
            "messagingSocketPath": "/tmp/x.sock", **extra}


def test_grok_dead_host_is_gone(dead_pid):
    assert rl.peer_gone(_proxy("grok", hostPid=dead_pid, hostProcStart="whatever"), live_router_pids=ROUTERS) is True


def test_grok_live_host_is_live():
    rec = _proxy("grok", hostPid=os.getpid(), hostProcStart=SELF_START)
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is False


def test_grok_reused_pid_is_gone():
    assert rl.peer_gone(_proxy("grok", hostPid=os.getpid(), hostProcStart="not-the-start"), live_router_pids=ROUTERS) is True


def test_grok_without_host_pid_has_no_witness():
    assert rl.peer_gone(_proxy("grok"), live_router_pids=ROUTERS) is None


def test_owner_router_gone_is_gone(dead_pid):
    rec = _proxy("grok", hostPid=os.getpid(), hostProcStart=SELF_START, unimatrixRouterPid=dead_pid)
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is True


def test_unstamped_record_owner_is_its_pid_only_when_a_known_router_pid():
    rec = {"pid": ROUTER, "sessionId": f"peer-x-{ROUTER}", "vendor": "grok", "hostPid": os.getpid(), "hostProcStart": SELF_START}
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is False
    assert rl.peer_gone({**rec, "vendor": "mistral"}, live_router_pids={ROUTER + 1}) is None


def test_unstamped_record_with_dead_pid_is_not_pruned_on_the_pid(dead_pid):
    rec = {"pid": dead_pid, "sessionId": f"peer-x-{dead_pid}", "vendor": "mistral"}
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is None


def test_real_claude_session_is_not_judged(dead_pid):
    rec = {"pid": dead_pid, "sessionId": "0cf351a3-6538-4a9b-814c-52b1b75a596c", "vendor": "claude", "procStart": "1"}
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is None
    assert rl.peer_gone(rec, live_router_pids=set()) is None


def test_non_dict_record_is_not_judged():
    assert rl.peer_gone(None, live_router_pids=ROUTERS) is None


def test_mistral_ended_host_session_is_gone(settings_home):
    ended = settings_home / "host-sessions" / "mistral"
    ended.mkdir(parents=True)
    (ended / "sid-1.json").write_text(json.dumps({"ended_at": 1}), encoding="utf-8")
    assert rl.peer_gone(_proxy("mistral", target="sid-1"), live_router_pids=ROUTERS) is True


def test_mistral_open_host_session_has_no_witness(settings_home):
    open_dir = settings_home / "host-sessions" / "mistral"
    open_dir.mkdir(parents=True)
    (open_dir / "sid-2.json").write_text(json.dumps({"pid": 1}), encoding="utf-8")
    assert rl.peer_gone(_proxy("mistral", target="sid-2"), live_router_pids=ROUTERS) is None


@pytest.mark.parametrize("vendor", ["mistral", "vibe"])
def test_host_session_row_with_dead_codex_pid_is_gone(vendor, dead_pid):
    rec = _proxy(vendor, target="sid-dead", codexPid=dead_pid, codexProcStart="Tue Dec  1 06:59:41 2026")
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is True


@pytest.mark.parametrize("vendor", ["mistral", "vibe"])
def test_host_session_row_with_live_matching_codex_holder_is_kept(vendor):
    rec = _proxy(vendor, target="sid-live", codexPid=os.getpid(), codexProcStart=SELF_START)
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is None


def test_host_session_row_with_reused_codex_pid_is_gone():
    rec = _proxy("mistral", target="sid-reused", codexPid=os.getpid(), codexProcStart="Mon Jan  1 00:00:00 2001")
    assert rl.peer_gone(rec, live_router_pids=ROUTERS) is True


def _leg(home, target, **rec):
    legs = home / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True, exist_ok=True)
    (legs / f"{target}.json").write_text(json.dumps(rec), encoding="utf-8")


def test_agy_dead_leg_and_dead_session_is_gone(settings_home, dead_pid):
    _leg(settings_home, "conv-a", pid=dead_pid, procStart="1", agy_pid=dead_pid, agy_proc_start="1")
    assert rl.peer_gone(_proxy("agy", target="conv-a"), live_router_pids=ROUTERS) is True


def test_agy_live_leg_is_live(settings_home):
    _leg(settings_home, "conv-b", pid=os.getpid(), procStart=SELF_START, agy_pid=os.getpid(), agy_proc_start=SELF_START)
    assert rl.peer_gone(_proxy("agy", target="conv-b"), live_router_pids=ROUTERS) is False


def test_agy_without_leg_record_has_no_witness(settings_home):
    assert rl.peer_gone(_proxy("agy", target="conv-missing"), live_router_pids=ROUTERS) is None


def test_codex_without_holder_lock_is_gone(settings_home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(settings_home / "codex"))
    target = "0cf351a3-6538-4a9b-814c-52b1b75a596c"
    assert rl.peer_gone(_proxy("codex", target=target), live_router_pids=ROUTERS) is True


def test_codex_live_holder_is_live(monkeypatch):
    monkeypatch.setattr(proc, "codex_holder_live", lambda row: True)
    assert rl.peer_gone(_proxy("codex", target="t"), live_router_pids=ROUTERS) is False


def test_codex_without_thread_has_no_witness():
    assert rl.peer_gone(_proxy("codex"), live_router_pids=ROUTERS) is None


def _transport(binding_ids):
    return {"pid": ROUTER, "sessionId": f"peer-t-{ROUTER}", "name": "t", "vendor": "transport",
            "unimatrixTransport": True, "unimatrixRouterPid": ROUTER}


def _binding(*sessions):
    ids = [["claude", local_box(), s] for s in sessions]
    return {"t": {"source_id": ids[0], "destination_id": ids[1], "source": "a", "destination": "b"}}


def _session_row(session, pid, start):
    return {"pid": pid, "procStart": start, "sessionId": session, "vendor": "claude",
            "messagingSocketPath": f"/tmp/{session}.sock", "box": local_box()}


def test_transport_face_with_both_ends_live_is_live():
    rows = [_session_row("s1", os.getpid(), SELF_START), _session_row("s2", os.getpid(), SELF_START)]
    rec = _transport(None)
    assert rl.peer_gone(rec, live_router_pids=ROUTERS, transport_bindings=_binding("s1", "s2"), session_rows=rows) is False


def test_transport_face_with_a_dead_end_is_gone(dead_pid):
    rows = [_session_row("s1", os.getpid(), SELF_START), _session_row("s2", dead_pid, "1")]
    assert rl.peer_gone(_transport(None), live_router_pids=ROUTERS,
                        transport_bindings=_binding("s1", "s2"), session_rows=rows) is True


def test_transport_face_with_a_missing_end_is_gone():
    rows = [_session_row("s1", os.getpid(), SELF_START)]
    assert rl.peer_gone(_transport(None), live_router_pids=ROUTERS,
                        transport_bindings=_binding("s1", "s2"), session_rows=rows) is True


def test_transport_face_without_bindings_has_no_witness():
    assert rl.peer_gone(_transport(None), live_router_pids=ROUTERS) is None
    assert rl.peer_gone(_transport(None), live_router_pids=ROUTERS, transport_bindings={}, session_rows=[]) is None


def test_unstamped_record_with_live_foreign_pid_is_not_judged():
    rec = {"pid": os.getpid() + 0, "sessionId": f"peer-x-{os.getpid()}", "vendor": "mistral"}
    assert rl.peer_gone(rec, live_router_pids={ROUTER + 1}) is None


@pytest.mark.parametrize("stamp, gone", [
    ("Wed Dec 23 02:30:00 2026", False),
    ("Tue Dec 22 21:30:00 2026", False),
    ("Wed Dec 23 03:30:00 2026", True),
])
def test_transport_face_over_a_utc_stamped_mac_end(monkeypatch, stamp, gone):
    monkeypatch.setattr(proc, "sys", SimpleNamespace(**{**vars(sys), "platform": "darwin"}))
    monkeypatch.setattr(proc, "time", SimpleNamespace(**{**vars(time), "localtime": lambda e: time.gmtime(e - 18000)}))
    monkeypatch.setattr(proc, "pid_alive", lambda pid: True)
    monkeypatch.setattr(proc, "proc_start", lambda pid, platform=None: "Tue Dec 22 21:30:00 2026")
    rows = [_session_row("s1", os.getpid(), stamp), _session_row("s2", os.getpid(), stamp)]
    assert rl.peer_gone(_transport(None), live_router_pids=ROUTERS,
                        transport_bindings=_binding("s1", "s2"), session_rows=rows) is gone


def _mirror(**extra):
    return {"pid": os.getpid(), "name": "n.machine-a", "vendor": "claude", "unimatrixMirror": True,
            "unimatrixClient": "10.0.0.5", "unimatrixRemoteSocket": "/far/a.sock", **extra}


def test_far_mirror_absent_from_far_roster_is_gone():
    rosters = {"10.0.0.5": [{"messagingSocketPath": "/far/other.sock"}]}
    assert rl.peer_gone(_mirror(), live_router_pids=ROUTERS, far_rosters=rosters) is True


def test_far_mirror_carried_by_far_roster_is_live():
    rosters = {"10.0.0.5": [{"messagingSocketPath": "/far/a.sock"}]}
    assert rl.peer_gone(_mirror(), live_router_pids=ROUTERS, far_rosters=rosters) is False


def test_roster_mirror_matches_by_mac_socket_path():
    rec = {"pid": os.getpid(), "name": "n", "unimatrixMirror": True, "unimatrixRemote": "u@machine-a.local",
           "macSocketPath": "/far/b.sock"}
    assert rl.peer_gone(rec, live_router_pids=ROUTERS, far_rosters={"machine-a.local": [{"macSocketPath": "/far/b.sock"}]}) is False
    assert rl.peer_gone(rec, live_router_pids=ROUTERS, far_rosters={"machine-a.local": []}) is True


def test_far_mirror_with_unreadable_roster_has_no_witness():
    assert rl.peer_gone(_mirror(), live_router_pids=ROUTERS) is None
    assert rl.peer_gone(_mirror(), live_router_pids=ROUTERS, far_rosters={"10.0.0.5": None}) is None
    assert rl.peer_gone(_mirror(), live_router_pids=ROUTERS, far_rosters={"other": []}) is None


def test_reply_inbox_mirror_is_not_judged():
    assert rl.peer_gone(_mirror(unimatrixReplyInbox=True), live_router_pids=ROUTERS, far_rosters={"10.0.0.5": []}) is None
