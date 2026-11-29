"""The roster sync unlinks loopback sockets no listed session owns and marks pipe or unknown-liveness owners stale."""
import importlib.util
import json
import os
import socket
import time
from pathlib import Path

import pytest
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from types import ModuleType

BIN = Path(__file__).resolve().parents[1]
HEX_LIVE = "a" * 32
HEX_DEAD = "b" * 32
HEX_ORPHAN = "c" * 32
HEX_NEW = "d" * 32
HEX_UNKNOWN = "e" * 32
REMOTE = "example-operator@192.168.0.174"


@pytest.fixture
def roster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> "ModuleType":
    spec = importlib.util.spec_from_file_location("unimatrix_roster_stale", BIN / "unimatrix-roster.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.chdir(tmp_path)
    sess, socks = tmp_path / "sessions", Path("socks")
    sess.mkdir()
    socks.mkdir()
    monkeypatch.setattr(mod, "sessions_dir", lambda: str(sess))
    monkeypatch.setattr(mod, "LOOPBACK_SOCKS", str(socks))
    monkeypatch.setattr(mod, "_is_win", lambda platform=None: False)
    monkeypatch.setattr(mod, "tree_kill_many", lambda pids: None)
    monkeypatch.setattr(mod, "_signal_pid", lambda pid, sig: None)  # survivor SIGKILL must not reach a real pid
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "home"))
    mod.sess, mod.socks = sess, socks
    return mod


def sock(roster, hexname, age: int = 3600):
    p = roster.socks / f"cc-msg-{hexname}.sock"
    p.write_text("")
    old = time.time() - age
    os.utime(p, (old, old))
    return p


def entry(roster, pid, name, endpoint, **extra):
    row = {"pid": pid, "name": name, "messagingSocketPath": str(endpoint), **extra}
    path = roster.sess / f"{pid}.json"
    path.write_text(json.dumps(row), encoding="utf-8")
    return path


def abandoned_socket(roster, hexname):
    endpoint = roster.socks / f"cc-msg-{hexname}.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
    os.utime(endpoint, (1, 1))
    return endpoint


def live_entry(roster, name, endpoint):
    me = os.getpid()
    return entry(roster, me, name, endpoint, procStart=roster.proc_start(me))


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_socket_with_no_listed_owner_is_unlinked_and_a_listed_one_kept(roster) -> None:
    live = sock(roster, HEX_LIVE)
    dead, orphan = (abandoned_socket(roster, name) for name in (HEX_DEAD, HEX_ORPHAN))
    live_entry(roster, "me", live)
    entry(roster, 999981, "gone", dead, procStart="gone")
    lines = []
    roster.reap_orphaned_mirrors(REMOTE, lines.append)
    assert live.exists()
    assert not dead.exists() and not orphan.exists()
    assert sum("unlinked stale socket" in m for m in lines) == 2


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_an_unlisted_listening_face_remains_reachable_without_message_or_auth_data(roster):
    endpoint = roster.socks / f"cc-msg-{HEX_LIVE}.sock"
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(endpoint))
        listener.listen()
        os.utime(endpoint, (1, 1))
        roster.reap_orphaned_mirrors(REMOTE, lambda _: None)
        assert endpoint.is_socket()
        listener.settimeout(0.2)
        probe, _ = listener.accept()
        with probe:
            assert probe.recv(1) == b""
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(endpoint))
            client.sendall(b"diagnostic")
            accepted, _ = listener.accept()
            with accepted:
                assert accepted.recv(10) == b"diagnostic"


def test_a_young_socket_is_spared_while_its_entry_may_not_exist_yet(roster) -> None:
    young = sock(roster, HEX_NEW, age=0)
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert young.exists()


def test_a_non_harness_name_is_never_unlinked(roster) -> None:
    other = roster.socks / "something-else.sock"
    other.write_text("")
    old = time.time() - 3600
    os.utime(other, (old, old))
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert other.exists()


def test_unreadable_session_file_suspends_every_unlink(roster) -> None:
    orphan = sock(roster, HEX_ORPHAN)
    (roster.sess / "1234.json").write_text("{not json", encoding="utf-8")
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert orphan.exists()


def test_unknown_liveness_owner_is_marked_stale_and_its_socket_kept(roster) -> None:
    held = sock(roster, HEX_UNKNOWN)
    path = roster.sess / "777.json"
    path.write_text(json.dumps({"pid": "x", "name": "odd", "messagingSocketPath": str(held)}), encoding="utf-8")
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert held.exists() and path.exists()
    d = json.loads(path.read_text())
    assert d["unimatrixStale"] is True and not roster.entry_listed(d)


def test_win32_pipe_entry_without_a_live_owner_is_marked_stale_not_deleted(roster) -> None:
    pipe = "\\\\.\\pipe\\LOCAL\\cc-msg-" + HEX_DEAD
    path = entry(roster, 999982, "ghost", pipe, procStart="gone")
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    d = json.loads(path.read_text())
    assert d["unimatrixStale"] is True and not roster.entry_listed(d)


def test_a_live_pipe_entry_is_not_marked_stale(roster) -> None:
    pipe = "\\\\.\\pipe\\LOCAL\\cc-msg-" + HEX_LIVE
    path = live_entry(roster, "me", pipe)
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert "unimatrixStale" not in json.loads(path.read_text())


def test_win32_never_unlinks_a_socket_file(roster, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: True)
    orphan = sock(roster, HEX_ORPHAN)
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert orphan.exists()


def test_a_live_unbacked_mirror_of_another_roster_keeps_its_socket(roster) -> None:
    held = sock(roster, HEX_UNKNOWN)
    me = os.getpid()
    entry(roster, me, "far-mirror", held, procStart=roster.proc_start(me), unimatrixRemote="other@box",
          macSocketPath="/far.sock", unimatrixFarSeen=1)
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert held.exists()


def test_a_live_entry_a_past_sweep_flagged_stale_is_listed_again(roster) -> None:
    # Router-written Codex faces are never rewritten, so a one-time flag must not hide a live face for good.
    pipe = "\\\\.\\pipe\\LOCAL\\cc-msg-" + HEX_LIVE
    me = os.getpid()
    row = {"pid": me, "name": "codex-face", "messagingSocketPath": pipe,
           "procStart": roster.proc_start(me), "unimatrixStale": True}
    assert roster.entry_listed(row)


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets required")
def test_live_agy_leg_and_router_ctl_sockets_are_preserved(roster) -> None:
    live_leg = sock(roster, HEX_LIVE)
    dead_leg = abandoned_socket(roster, HEX_DEAD)
    legs = roster.settings_home() / "unimatrix" / "agy-legs"
    legs.mkdir(parents=True)
    (legs / "conv-live.json").write_text(json.dumps({"pid": os.getpid(), "endpoint": str(live_leg)}), encoding="utf-8")
    (legs / "conv-dead.json").write_text(json.dumps({"pid": 999981, "endpoint": str(dead_leg)}), encoding="utf-8")
    ctl = Path(roster.local_endpoint("unimatrix-peer-router"))
    ctl.write_text("")
    old = time.time() - 3600
    os.utime(ctl, (old, old))
    router_dir = roster.settings_home() / "unimatrix" / "router"
    router_dir.mkdir(parents=True)
    (router_dir / "router.pid.json").write_text(json.dumps({"pid": os.getpid()}), encoding="utf-8")
    roster.reap_orphaned_mirrors(REMOTE, lambda m: None)
    assert live_leg.exists()
    assert ctl.exists()
    assert not dead_leg.exists()
