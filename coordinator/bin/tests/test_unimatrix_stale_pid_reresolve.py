"""The far relay's send-session reaches the addressed session's live holder, or refuses `name gone:`.

Pinned cases: the mirrored far pid now holds another session (pid reuse), the addressed sessionId lives on
under a new name (rename), the addressed name's unique live holder carries a new sessionId, and no live
holder exists. Hop pinned: relay `_session_path`, the resolver behind
`send-session <pid> <digest> <name-digest> <session-id>`, and the bridge's reading of its refusals; both
endpoint kinds are covered.
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_unimatrix_bridge_delivery import FAR_SID, bridge, record_ssh, send_many  # noqa: E402,F401
from test_unimatrix_scripts import load  # noqa: E402

pytestmark = pytest.mark.spawns_process

ADDRESSED, ADDRESSED_SID = "experiments-39", "aaaaaaaa-0000-4000-8000-000000000001"
OTHER, OTHER_SID = "Muse EM C6 handoff recovery", "bbbbbbbb-0000-4000-8000-000000000002"
REUSED_PID, LIVE_PID = 14567, 14999


@pytest.fixture(params=["pipe", "socket"])
def world(request, monkeypatch):
    """A relay whose `entries()` is a settable list of live registry rows and whose endpoints suit the kind."""
    relay = load("relay")
    kind = request.param
    tmp = Path(tempfile.mkdtemp(prefix="ur", dir="/tmp" if os.name != "nt" else None))
    held = []

    def endpoint(tag):
        if kind == "pipe":
            return relay.PIPE_PREFIX + f"cc-msg-{tag}"
        path = str(tmp / f"{tag}.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)
        held.append(s)
        return path

    rows = []
    monkeypatch.setattr(relay, "endpoint_kind", lambda platform=None: kind)
    monkeypatch.setattr(relay, "entries", lambda: iter(rows))
    monkeypatch.setattr(relay, "_router_resolve", lambda name: None)
    monkeypatch.setattr(relay, "record_delivery", lambda row, now=None: None)
    monkeypatch.setattr(relay, "session_sock_dirs", lambda: {os.path.realpath(str(tmp))})
    monkeypatch.setattr(relay, "_own_box", lambda: None)
    relay._REACHED.clear()

    def hold(pid, name, sid, tag):
        sock = endpoint(tag)
        rows.append((pid, {"pid": pid, "name": name, "sessionId": sid, "vendor": "claude",
                           "messagingSocketPath": sock}, None))
        return sock

    class World:
        pass

    w = World()
    w.relay, w.hold, w.rows = relay, hold, rows
    yield w
    for s in held:
        s.close()
    shutil.rmtree(tmp, ignore_errors=True)


def _send(w, pid, far_sock, name=ADDRESSED, sid=ADDRESSED_SID):
    r = w.relay
    return r._session_path(pid, r.socket_digest(far_sock), r.name_digest(name), sid)


def test_pid_reused_by_another_session_reaches_the_addressed_sessions_live_pid(world):
    old_sock = world.hold(REUSED_PID, OTHER, OTHER_SID, "reused")
    live_sock = world.hold(LIVE_PID, ADDRESSED, ADDRESSED_SID, "live")
    assert old_sock != live_sock
    got = _send(world, REUSED_PID, old_sock)
    assert got == live_sock
    assert world.relay._REACHED["pid"] == LIVE_PID and world.relay._REACHED["session"] == ADDRESSED_SID


def test_renamed_session_is_reached_by_its_session_id(world):
    sock = world.hold(REUSED_PID, "experiments-39-renamed", ADDRESSED_SID, "renamed")
    got = _send(world, REUSED_PID, sock)
    assert got == sock
    assert world.relay._REACHED["session"] == ADDRESSED_SID


def test_restarted_session_with_a_new_id_is_reached_by_its_unique_name(world):
    old_sock = world.hold(REUSED_PID, OTHER, OTHER_SID, "reused")
    live_sock = world.hold(LIVE_PID, ADDRESSED, "cccccccc-0000-4000-8000-000000000003", "restarted")
    got = _send(world, REUSED_PID, old_sock)
    assert got == live_sock
    assert world.relay._REACHED["pid"] == LIVE_PID


def test_two_live_holders_of_the_addressed_name_stay_ambiguous(world):
    old_sock = world.hold(REUSED_PID, OTHER, OTHER_SID, "reused")
    world.hold(LIVE_PID, ADDRESSED, "cccccccc-0000-4000-8000-000000000003", "one")
    world.hold(LIVE_PID + 1, ADDRESSED, "dddddddd-0000-4000-8000-000000000004", "two")
    with pytest.raises(SystemExit) as refused:
        _send(world, REUSED_PID, old_sock)
    assert str(refused.value).startswith("ambiguous: ")


def test_no_live_holder_refuses_name_gone(world):
    old_sock = world.hold(REUSED_PID, OTHER, OTHER_SID, "reused")
    with pytest.raises(SystemExit) as refused:
        _send(world, REUSED_PID, old_sock)
    assert str(refused.value) == f"name gone: {world.relay.name_digest(ADDRESSED)}"


def test_the_addressed_session_on_its_own_pid_is_reached_unchanged(world):
    sock = world.hold(REUSED_PID, ADDRESSED, ADDRESSED_SID, "own")
    world.hold(LIVE_PID, OTHER, OTHER_SID, "bystander")
    assert _send(world, REUSED_PID, sock) == sock
    assert world.relay._REACHED["pid"] == REUSED_PID


def test_a_pid_with_no_entry_keeps_the_pid_gone_refusal(world):
    world.hold(LIVE_PID, ADDRESSED, ADDRESSED_SID, "live")
    with pytest.raises(SystemExit) as refused:
        _send(world, REUSED_PID, "/far/cc-socks/gone.sock")
    assert str(refused.value) == f"no live session with pid {REUSED_PID}"


def test_send_named_without_a_session_id_still_refuses_a_mismatch(world):
    old_sock = world.hold(REUSED_PID, OTHER, OTHER_SID, "reused")
    world.hold(LIVE_PID, ADDRESSED, ADDRESSED_SID, "live")
    r = world.relay
    with pytest.raises(SystemExit) as refused:
        r._session_path(REUSED_PID, r.socket_digest(old_sock), r.name_digest(ADDRESSED))
    assert str(refused.value).startswith("target mismatch: ")


def test_the_bridge_reports_name_gone_with_the_name_and_marks_no_misroute(bridge, monkeypatch):
    refusal = f"name gone: {hashlib.sha256(b'far-session').hexdigest()[:16]}\n".encode()
    calls = record_ssh(monkeypatch, lambda cmd, data: subprocess.CompletedProcess([], 1, b"", refusal))
    send_many(bridge, 2)
    assert len(calls) == 1
    status = bridge.delivery_status()
    assert [s.split()[0] for s in status] == ["FAILED", "FAILED"] and "name gone: far-session" in status[0]
    assert len(bridge.written) == 2 and all("name gone: far-session" in json.loads(f)["message"] for _, f in bridge.written)
    assert not (Path(bridge.SESSIONS) / f"{os.getpid()}.misroute").exists()


def test_a_reply_from_the_addressed_session_under_a_new_name_is_not_a_misdelivery(bridge, monkeypatch):
    def answer(cmd, data):
        rows = [{"ok": True, "digest": hashlib.sha256(line).hexdigest(), "reached": "renamed-far",
                 "reached_session": FAR_SID, "reached_box": "farbox"} for line in data.splitlines()]
        return subprocess.CompletedProcess([], 0, "".join(json.dumps(r) + "\n" for r in rows).encode(), b"")

    record_ssh(monkeypatch, answer)
    send_many(bridge, 1)
    assert bridge.delivery_status()[0].split()[0] != "FAILED"
    assert not (Path(bridge.SESSIONS) / f"{os.getpid()}.misroute").exists()


def test_a_reply_from_a_different_session_under_another_name_is_still_a_misdelivery(bridge, monkeypatch):
    def answer(cmd, data):
        rows = [{"ok": True, "digest": hashlib.sha256(line).hexdigest(), "reached": "someone-else",
                 "reached_session": "other-sid", "reached_box": "farbox"} for line in data.splitlines()]
        return subprocess.CompletedProcess([], 0, "".join(json.dumps(r) + "\n" for r in rows).encode(), b"")

    record_ssh(monkeypatch, answer)
    send_many(bridge, 1)
    assert bridge.delivery_status()[0].split()[0] == "FAILED"
