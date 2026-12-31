"""A far `from=` is never left as the far /tmp/cc-socks path, and a mirror's session name carries its box."""
import importlib.util
import json
import socket
import sys
import threading
import types
from pathlib import Path

import pytest

pytestmark = [pytest.mark.complete, pytest.mark.usefixtures("ssh_reaches_no_box")]

BIN = Path(__file__).resolve().parents[1]
FAR_SOCK = "/tmp/cc-socks/4242.sock"
FAR_CC_MSG = "/tmp/cc-socks/cc-msg-" + "f" * 32 + ".sock"
WIN_PIPE = "\\\\.\\pipe\\LOCAL\\cc-msg-" + "a" * 32
POSIX_EP = "/tmp/cc-socks/cc-msg-" + "b" * 32 + ".sock"


def load(name):
    spec = importlib.util.spec_from_file_location(f"unimatrix_{name}", BIN / f"unimatrix-{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def frame_from(src, name="far-1"):
    content = f'<cross-session-message from="uds:{src}" from-name="{name}">\nhi\n</cross-session-message>'
    return {"from": "uds:" + src, "message": {"role": "user", "content": content}}


def localized(inbox, frame, mirrors, box="boxlan"):
    inbox._mirrors = lambda: iter(mirrors)
    return json.loads(inbox.localize(frame, b"raw", box))


@pytest.mark.parametrize("endpoint", [WIN_PIPE, POSIX_EP])
def test_unmatched_socket_resolves_to_the_mirror_of_the_same_named_session(endpoint):
    inbox = load("inbox")
    mirror = {"name": "far-1.boxlan", "macSocketPath": FAR_SOCK, "messagingSocketPath": endpoint}
    out = localized(inbox, frame_from(FAR_CC_MSG), [mirror])
    assert out["from"] == "uds:" + endpoint
    assert f'from="uds:{endpoint}"' in out["message"]["content"]
    assert "/tmp/cc-socks/cc-msg-" + "f" * 32 not in json.dumps(out)


def test_name_match_is_per_box():
    inbox = load("inbox")
    other = {"name": "far-1.otherbox", "macSocketPath": FAR_SOCK, "messagingSocketPath": POSIX_EP}
    inbox._mirrors = lambda: iter([other])
    line = json.dumps(frame_from(FAR_CC_MSG)).encode()
    out = json.loads(inbox.localize(frame_from(FAR_CC_MSG), line, "boxlan"))
    assert out["from"] == "uds:" + FAR_CC_MSG
    assert 'from="far-1"' in out["message"]["content"] and "uds:" + FAR_CC_MSG not in out["message"]["content"]


@pytest.mark.parametrize("src", [FAR_CC_MSG, WIN_PIPE])
def test_no_resolvable_endpoint_gives_the_reply_attribute_the_sender_name_not_the_far_path(src):
    inbox = load("inbox")
    out = localized(inbox, frame_from(src), [])
    assert 'from="far-1"' in out["message"]["content"]
    assert src not in out["message"]["content"]
    assert out["from"] == "uds:" + src  # the receiving inbox checks the frame-level from


def test_frame_without_from_name_is_untouched():
    inbox = load("inbox")
    bare = {"from": "uds:" + FAR_CC_MSG, "message": {"content": "no attrs"}}
    inbox._mirrors = lambda: iter([])
    assert inbox.localize(bare, b"raw", "boxlan") == b"raw"


@pytest.mark.skipif(sys.platform == "win32", reason="unix-socket receiver")
def test_unmapped_far_sender_frame_is_delivered_to_the_receiving_endpoint_name_routed(tmp_path, monkeypatch):
    inbox = load("inbox")
    inbox._mirrors = lambda: iter([])
    inbox.log = types.SimpleNamespace(write=lambda _s: None)
    monkeypatch.setattr(inbox, "SESSIONS", str(tmp_path / "sessions"))
    monkeypatch.chdir(tmp_path)  # a relative bind keeps the path under the sun_path limit
    endpoint = "r.sock"
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(endpoint)
    srv.listen(1)
    got = []

    def accept():
        c, _ = srv.accept()
        buf = b""
        while chunk := c.recv(65536):
            buf += chunk
        got.append(buf)
        c.close()

    t = threading.Thread(target=accept)
    t.start()
    frame = frame_from(FAR_CC_MSG)
    inbox.deliver_frame(frame, json.dumps(frame).encode() + b"\n", b"", endpoint, "boxlan")
    t.join(5)
    srv.close()
    assert len(got) == 1
    arrived = json.loads(got[0].splitlines()[-1])
    assert arrived["from"] == "uds:" + FAR_CC_MSG
    assert 'from="far-1"' in arrived["message"]["content"] and FAR_CC_MSG not in arrived["message"]["content"]


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    mod = load("bridge")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(mod, "SESSIONS", str(sessions))
    mod.cfg = types.SimpleNamespace(remote="boxlan")
    mod.log = open(tmp_path / "b.log", "a", encoding="utf-8")
    mod.sessions_dir = sessions
    yield mod
    mod.log.close()


def _bridge_localize(bridge, frame):
    out, port = bridge.localize_from(json.dumps(frame).encode() + b"\n")
    return json.loads(out.splitlines()[-1]), port


@pytest.mark.parametrize("src", [WIN_PIPE, FAR_CC_MSG])
def test_bridge_unmapped_far_from_of_either_os_shape_is_named_never_passed_through_as_localized(bridge, src):
    out, port = _bridge_localize(bridge, frame_from(src))
    assert port is None
    assert 'from="far-1"' in out["message"]["content"] and src not in out["message"]["content"]


def test_bridge_from_that_is_a_registered_local_address_is_left_alone(bridge):
    (bridge.sessions_dir / "7.json").write_text(json.dumps({"pid": 7, "messagingSocketPath": WIN_PIPE}))
    sent = frame_from(WIN_PIPE)
    out, _ = _bridge_localize(bridge, sent)
    assert out == sent


def test_bridge_mapped_far_from_still_resolves_to_its_mirror(bridge):
    (bridge.sessions_dir / "8.json").write_text(json.dumps(
        {"pid": 8, "unimatrixMirror": True, "unimatrixRemote": "boxlan", "macSocketPath": FAR_CC_MSG,
         "messagingSocketPath": POSIX_EP}))
    frame = {**frame_from(FAR_CC_MSG), "msg_id": "relay-probe", "original_sent_at": 1234.5}
    out, _ = _bridge_localize(bridge, frame)
    assert out["from"] == "uds:" + POSIX_EP
    assert out["msg_id"] == "relay-probe" and out["original_sent_at"] == 1234.5


@pytest.mark.parametrize("remote", ["boxlan", "me@boxlan", "me@192.168.0.175"])
def test_collision_label_has_no_at_and_bare_name_recovers_a_hyphenated_session_name(remote):
    roster = load("roster")
    label = roster.labelled("example-retrieval-repo-8c", remote)
    assert "@" not in label
    assert label.endswith(remote.rpartition("@")[2])
    assert roster.bare_name(label) == "example-retrieval-repo-8c"
    assert roster.labelled(label, remote) == label
    assert roster.bare_name("example-retrieval-repo-8c") == "example-retrieval-repo-8c"


def test_inbox_localize_unmatched_sender_gets_the_box_reply_inbox_not_the_roster_label():
    inbox = load("inbox")
    reply = {"unimatrixMirror": True, "unimatrixReplyInbox": True, "unimatrixClient": "192.168.0.175",
             "messagingSocketPath": POSIX_EP}
    out = localized(inbox, frame_from(FAR_CC_MSG, "example-retrieval-repo-8c"), [reply], box="192.168.0.175")
    assert out["from"] == "uds:" + POSIX_EP
    assert "example-retrieval-repo-8c.192.168.0.175" not in json.dumps(out)


@pytest.fixture
def roster_env(tmp_path, monkeypatch):
    roster = load("roster")
    sessions = tmp_path / "sessions"
    sessions.mkdir()

    class P:
        pid = 31337

    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))
    monkeypatch.setattr(roster, "spawn", lambda cmd: P())
    monkeypatch.setattr(roster, "proc_start", lambda pid, platform=None: "1")
    monkeypatch.setattr(roster.time, "sleep", lambda s: None)
    # The pids here are made up, and one can belong to a real process of this box.
    monkeypatch.setattr(roster, "tree_kill_many", lambda pids: None)
    monkeypatch.setattr(roster, "_signal_pid", lambda pid, sig: None)
    liveness = roster._liveness()
    monkeypatch.setattr(liveness, "pid_alive", lambda pid: roster.pid_alive(pid))
    monkeypatch.setattr(liveness, "supervisor_live", lambda rec: True)
    return roster, sessions


@pytest.mark.parametrize("win,endpoint", [(True, WIN_PIPE), (False, POSIX_EP)])
@pytest.mark.parametrize("remote,box", [("boxlan", "boxlan"), ("me@boxlan", "boxlan")])
def test_mirror_session_name_is_bare_without_a_collision_and_boxed_with_one(roster_env, monkeypatch, tmp_path, win, endpoint, remote, box):
    roster, sessions = roster_env
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: win)
    monkeypatch.setattr(roster, "local_endpoint", lambda sock, platform=None: endpoint)
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    if not win:
        monkeypatch.setattr(roster.os, "makedirs", lambda *a, **k: None)
    cfg = roster.parse_args([str(tmp_path / "b.log"), "--remote", remote, "--key", "k"])
    row = {"entry": {"pid": 4242, "name": "far-1", "messagingSocketPath": FAR_SOCK}, "key": "K"}
    roster.mirror(row, cfg, lambda m: None)
    entry = json.loads((sessions / "31337.json").read_text())
    assert entry["name"] == f"far-1.{box}"
    assert entry["macSocketPath"] == FAR_SOCK

    (sessions / "31337.json").unlink()
    (sessions / "77.json").write_text(json.dumps({"pid": 77, "name": "far-1"}))
    roster.mirror(row, cfg, lambda m: None)
    assert json.loads((sessions / "31337.json").read_text())["name"] == f"far-1.{box}"


def _mirror_once(roster, monkeypatch, tmp_path, name):
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: True)
    monkeypatch.setattr(roster, "local_endpoint", lambda sock, platform=None: WIN_PIPE)
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    cfg = roster.parse_args([str(tmp_path / "b.log"), "--remote", "boxlan", "--key", "k"])
    roster.mirror({"entry": {"pid": 4242, "name": name, "messagingSocketPath": FAR_SOCK}, "key": "K"}, cfg, lambda m: None)


def test_remirroring_a_labelled_name_never_stacks_the_label(roster_env, monkeypatch, tmp_path):
    roster, sessions = roster_env
    (sessions / "77.json").write_text(json.dumps({"pid": 77, "name": "far-1"}))
    _mirror_once(roster, monkeypatch, tmp_path, "far-1.boxlan")
    assert json.loads((sessions / "31337.json").read_text())["name"] == "far-1.boxlan"


def test_a_stale_mirror_of_the_same_far_session_is_not_a_collision(roster_env, monkeypatch, tmp_path):
    roster, sessions = roster_env
    (sessions / "88.json").write_text(json.dumps({"pid": 88, "name": "far-1", "macSocketPath": FAR_SOCK}))
    _mirror_once(roster, monkeypatch, tmp_path, "far-1")
    assert json.loads((sessions / "31337.json").read_text())["name"] == "far-1.boxlan"


def test_a_dead_session_with_the_same_name_is_not_a_collision(roster_env, monkeypatch, tmp_path):
    roster, sessions = roster_env
    (sessions / "99.json").write_text(json.dumps({"pid": 99, "name": "far-1"}))
    monkeypatch.setattr(roster, "_is_win", lambda platform=None: True)
    monkeypatch.setattr(roster, "local_endpoint", lambda sock, platform=None: WIN_PIPE)
    monkeypatch.setattr(roster, "pid_alive", lambda pid: pid != 99)
    cfg = roster.parse_args([str(tmp_path / "b.log"), "--remote", "boxlan", "--key", "k"])
    roster.mirror({"entry": {"pid": 4242, "name": "far-1", "messagingSocketPath": FAR_SOCK}, "key": "K"}, cfg, lambda m: None)
    assert json.loads((sessions / "31337.json").read_text())["name"] == "far-1.boxlan"


def test_a_mirror_on_another_box_with_the_same_name_forces_labels(roster_env, monkeypatch, tmp_path):
    roster, sessions = roster_env
    (sessions / "66.json").write_text(json.dumps(
        {"pid": 66, "name": "far-1", "macSocketPath": "/tmp/cc-socks/other.sock", "unimatrixMirror": True}))
    _mirror_once(roster, monkeypatch, tmp_path, "far-1")
    assert json.loads((sessions / "31337.json").read_text())["name"] == "far-1.boxlan"


def test_labelled_mirror_still_suppresses_a_duplicate_of_its_session(roster_env, monkeypatch):
    roster, sessions = roster_env
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    (sessions / "50.json").write_text(json.dumps(
        {"pid": 50, "name": "far-1.boxlan", "unimatrixMirror": True, "macSocketPath": FAR_SOCK,
         **roster.supervisor_fields(), **roster.far_seen_fields()}))
    assert roster.inbound_names() == {"far-1"}
    rows = [{"entry": {"pid": 1, "name": "far-1", "messagingSocketPath": "/tmp/cc-socks/1.sock"}},
            {"entry": {"pid": 2, "name": "far-2", "messagingSocketPath": "/tmp/cc-socks/2.sock"}}]
    assert list(roster.mirrorable(rows, set(), roster.inbound_names())) == ["/tmp/cc-socks/2.sock"]
    labelled_row = [{"entry": {"pid": 1, "name": "far-1.boxlan", "messagingSocketPath": "/tmp/cc-socks/1.sock"}}]
    assert roster.mirrorable(labelled_row, set(), {"far-1"}) == {}


def test_sync_relabels_a_live_mirror_when_a_local_session_takes_its_bare_name_and_unlabels_when_it_leaves(roster_env, monkeypatch, tmp_path):
    roster, sessions = roster_env
    monkeypatch.setattr(roster, "pid_alive", lambda pid: pid != 99)
    cfg = roster.parse_args([str(tmp_path / "b.log"), "--remote", "boxlan", "--key", "k"])

    class Live:
        pid = 31337

        def poll(self):
            return None

    (sessions / "31337.json").write_text(json.dumps(
        {"pid": 31337, "name": "far-1", "macSocketPath": FAR_SOCK, "unimatrixMirror": True}))
    rows = {FAR_SOCK: {"entry": {"pid": 4242, "name": "far-1", "messagingSocketPath": FAR_SOCK}, "key": "K"}}
    bridges = {FAR_SOCK: Live()}
    name = lambda: json.loads((sessions / "31337.json").read_text())["name"]

    roster.sync(bridges, rows, cfg, lambda m: None)
    assert name() == "far-1.boxlan"
    (sessions / "77.json").write_text(json.dumps({"pid": 77, "name": "far-1"}))
    roster.sync(bridges, rows, cfg, lambda m: None)
    assert name() == "far-1.boxlan"
    (sessions / "77.json").write_text(json.dumps({"pid": 99, "name": "far-1"}))
    roster.sync(bridges, rows, cfg, lambda m: None)
    assert name() == "far-1.boxlan"


def test_a_far_name_with_a_foreign_dot_is_hyphenated_and_this_boxs_label_is_kept(roster_env, monkeypatch):
    roster, sessions = roster_env
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    assert roster.mirror_name("far.1", "boxlan") == "far-1"
    assert roster.mirror_name("far-1.boxlan", "boxlan") == "far-1"
    (sessions / "77.json").write_text(json.dumps({"pid": 77, "name": "far-1"}))
    assert roster.mirror_name("far.1", "boxlan") == "far-1.boxlan"


def test_sync_scans_the_sessions_dir_once_per_pass_and_a_new_mirror_counts_as_a_taken_name(roster_env, monkeypatch, tmp_path):
    roster, sessions = roster_env
    monkeypatch.setattr(roster, "pid_alive", lambda pid: True)
    cfg = roster.parse_args([str(tmp_path / "b.log"), "--remote", "boxlan", "--key", "k"])
    scans = []
    real = roster.live_sessions
    monkeypatch.setattr(roster, "live_sessions", lambda: scans.append(1) or real())
    names = {}

    class Live:
        def __init__(self, pid):
            self.pid = pid

        def poll(self):
            return None

    socks = ["/tmp/cc-socks/a.sock", "/tmp/cc-socks/b.sock"]
    rows = {}
    bridges = {}
    for i, s in enumerate(socks):
        (sessions / f"{500 + i}.json").write_text(json.dumps(
            {"pid": 500 + i, "name": "far-1", "macSocketPath": s, "unimatrixMirror": True}))
        rows[s] = {"entry": {"pid": 40 + i, "name": "far-1", "messagingSocketPath": s}, "key": "K"}
        bridges[s] = Live(500 + i)
    roster.sync(bridges, rows, cfg, lambda m: None)
    assert len(scans) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="process groups are POSIX")
@pytest.mark.parametrize("group", [0, 1])
def test_a_pid_of_the_kernels_group_is_never_signalled(monkeypatch, group):
    roster = load("roster")
    sent = []
    monkeypatch.setattr(roster.os, "getpgid", lambda pid: group)
    monkeypatch.setattr(roster.os, "getpgrp", lambda: 4242)
    monkeypatch.setattr(roster.os, "killpg", lambda pgid, sig: sent.append((pgid, sig)))
    monkeypatch.setattr(roster.os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(roster.time, "sleep", lambda s: None)
    roster.tree_kill_many([500])
    assert sent == []
