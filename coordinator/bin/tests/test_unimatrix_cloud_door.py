"""A cloud session reaches one box through `unimatrix-https`, and stays a messaging-only peer there."""
import importlib.util
import io
import json
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BIN))
from _unimatrix import cloud_door, gem_holder, paths, protocol, sender_role  # noqa: E402

LABEL = "env1-9c64837d"
SID = "2222bbbb-bbbb-4bbb-8bbb-222222222222"


def _load(name, alias):
    spec = importlib.util.spec_from_file_location(alias, BIN / name)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[alias] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def cloud(monkeypatch, tmp_path):
    for name, value in {"UNIMATRIX_CLOUD_DOOR_URL": "https://door.example", "UNIMATRIX_CLOUD_DOOR_BOX": "Mac-mini",
                        "UNIMATRIX_CLOUD_NAME": "env1", "CLAUDE_CODE_REMOTE_SESSION_ID": "cse_test1",
                        "COORDINATOR_SETTINGS_HOME": str(tmp_path)}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("UNIMATRIX_CLOUD_VM", raising=False)


def _no_process(*_a, **_k):
    raise AssertionError("a cloud session started a process of its own")


def test_the_label_comes_from_the_session_id_and_only_with_a_whole_setup(cloud, monkeypatch):
    # The same digest as `link.rs :: vm`, so the door and these scripts agree.
    assert paths.local_box() == cloud_door.label() == LABEL
    for name in ("UNIMATRIX_CLOUD_DOOR_URL", "UNIMATRIX_CLOUD_DOOR_BOX", "UNIMATRIX_CLOUD_NAME", "CLAUDE_CODE_REMOTE_SESSION_ID"):
        with monkeypatch.context() as m:
            m.delenv(name)
            assert not cloud_door.configured() and cloud_door.label() == ""
            assert paths.local_box() == paths.box_id(paths.socket.gethostname())


def test_a_restart_of_the_vm_does_not_change_the_address(cloud, monkeypatch):
    def row(name, source):
        return {"name": name, "nameSource": source, "sessionId": SID, "cwd": "/home/user/agent-klabauter", "vendor": "claude"}

    assert protocol.minted_name(row("user-e6", "derived")) == protocol.minted_name(row("user-fd", "derived")) == "agent-klabauter-2222"
    assert cloud_door.mirror_name(row("A title. With dots", "auto")) == "agent-klabauter-2222"
    far = {**row("em.mac-mini", "derived"), "unimatrixRemote": "mac-mini"}
    assert protocol.minted_name(far) == "em.mac-mini"
    monkeypatch.delenv("UNIMATRIX_CLOUD_DOOR_URL")
    assert protocol.minted_name(row("user-e6", "derived")) == "user-e6"


def test_the_leg_stands_for_ssh_for_the_door_box_only(cloud, monkeypatch):
    mux = _load("lib/unimatrix_box_mux.py", "cloud_door_mux")
    leg = [str(cloud_door.program()), "leg", "mac-mini"]
    for remote in ("Mac-mini", "mac-mini-lan", "example-operator@mac-mini.local"):
        channel = mux.for_remote(remote, key="unused", mux_options=lambda h: ["-o", "ControlMaster=auto"], extra=["-o", "ConnectTimeout=1"])
        assert channel._argv() == leg
    assert mux.ssh_argv("machine-a", "k", "machine-a")[0] == "ssh"
    monkeypatch.delenv("UNIMATRIX_CLOUD_DOOR_URL")
    assert mux.ssh_argv("mac-mini", "k", "mac-mini")[0] == "ssh"


def test_a_send_without_the_program_is_a_fault_of_the_way(cloud):
    mux = _load("lib/unimatrix_box_mux.py", "cloud_door_mux_missing")
    done = mux.run_shared_send(mux.for_remote("mac-mini", key=""), "send-session 1 a b c", b"{}\n", 5)
    assert done.returncode == 255


def test_the_roster_supervisor_needs_no_key_no_ssh_and_no_probe(cloud, monkeypatch, tmp_path):
    roster = _load("unimatrix-roster.py", "cloud_door_roster")
    monkeypatch.setattr(roster.subprocess, "run", _no_process)
    cfg = roster.parse_args([str(tmp_path / "log"), "--remote", "mac-mini"])
    roster.require_relay_key(cfg)
    roster.ensure_key_loaded(cfg.key)
    assert (cfg.key, roster.remote_ip("mac-mini")) == ("", "")
    assert roster.link_probe("mac-mini") == (True, "")

    answers = [subprocess.CompletedProcess([], 255, b"", b"the door refused the token\n"), subprocess.CompletedProcess([], 0, b'{"entry": {}}\n', b"")]
    channel = types.SimpleNamespace(run=lambda *_a, **_k: answers.pop(0))
    monkeypatch.setattr(roster, "_box_mux", lambda: types.SimpleNamespace(for_remote=lambda *_a, **_k: channel))
    with pytest.raises(roster.RosterRefused):
        roster._roster_once("mac-mini", "", None)
    assert roster.link_probe("mac-mini") == (False, "the door refused the token")
    assert roster._roster_once("mac-mini", "", None) == [{"entry": {}}]
    assert roster.link_probe("mac-mini") == (True, "")


def test_this_side_always_holds_the_mirror(cloud):
    mirror_all = _load("unimatrix-mirror-all.py", "cloud_door_mirror_all")
    assert mirror_all.far_owns_mirror(types.SimpleNamespace(remote="mac-mini"), print) is False


def test_the_mirror_is_offered_under_the_fleet_name(cloud, monkeypatch, tmp_path):
    inbox = _load("unimatrix-inbox.py", "cloud_door_inbox")
    monkeypatch.setattr(inbox, "SESSIONS", str(tmp_path))
    monkeypatch.setattr(inbox, "log", io.StringIO(), raising=False)
    endpoint = str(tmp_path / "s.sock")
    row = {"pid": 7, "name": "user-e6", "nameSource": "derived", "sessionId": SID, "cwd": "/home/user/agent-klabauter", "messagingSocketPath": endpoint}
    (tmp_path / "7.json").write_text(json.dumps(row), encoding="utf-8")
    (tmp_path / inbox._roster().key_name(7, endpoint)).write_text("{}", encoding="utf-8")
    frame = inbox.mux_add_frame("agent-klabauter-2222", 7, endpoint)
    assert (frame["name"], frame["entry"]["name"]) == ("agent-klabauter-2222", "agent-klabauter-2222")


def _autolink(monkeypatch, tmp_path, answer):
    autolink = _load("unimatrix-autolink.py", "cloud_door_autolink")
    roster = _load("unimatrix-roster.py", "cloud_door_autolink_roster")
    monkeypatch.setattr(autolink, "supervise_router", lambda *_a, **_k: None)
    monkeypatch.setattr(autolink.subprocess, "run", _no_process)
    monkeypatch.setattr(roster, "proc_start", lambda _pid: "start")
    channel = types.SimpleNamespace(run=lambda *_a, **_k: subprocess.CompletedProcess([], *answer))
    monkeypatch.setattr(roster, "_box_mux", lambda: types.SimpleNamespace(for_remote=lambda *_a, **_k: channel))
    started = []

    def spawn(cmd, *_a, **_k):
        started.append(cmd)
        return types.SimpleNamespace(pid=4000 + len(started))
    cloud_door.program().parent.mkdir(parents=True)
    cloud_door.program().write_text("", encoding="utf-8")
    autolink.run(roster=roster, spawn=spawn, membership=None)
    return started, (tmp_path / "unimatrix" / "autolink.log").read_text(encoding="utf-8") if not started else ""


def test_autolink_links_the_door_box_and_no_other(cloud, monkeypatch, tmp_path):
    started, _ = _autolink(monkeypatch, tmp_path, (0, b"{}\n", b""))
    assert len(started) == 2
    assert all(cmd[cmd.index("--remote") + 1] == "mac-mini" for cmd in started)


def test_autolink_tries_no_second_way_when_the_door_is_silent(cloud, monkeypatch, tmp_path):
    started, log = _autolink(monkeypatch, tmp_path, (255, b"", b"no answer from the door\n"))
    assert started == []
    assert "no answer from the door" in log


def test_the_reports_that_need_ssh_say_what_to_run_instead(cloud, monkeypatch):
    out = io.StringIO()
    assert _load("unimatrix-inbound-gate.py", "cloud_door_gate").main([], out=out) == 0
    assert "unimatrix-https check" in out.getvalue()
    doctor, out = _load("unimatrix-doctor.py", "cloud_door_doctor"), io.StringIO()
    assert doctor.main([], out=out) == 1 and "is missing" in out.getvalue()
    cloud_door.program().parent.mkdir(parents=True)
    cloud_door.program().write_text("", encoding="utf-8")
    run = lambda argv, **_k: subprocess.CompletedProcess(argv, 0, b"PASS health\n", b"")  # noqa: E731
    out = io.StringIO()
    assert doctor.main([], run=run, out=out) == 0 and out.getvalue() == "PASS health\n"


def test_the_relay_takes_the_doors_label_as_its_caller_and_never_over_ssh(monkeypatch):
    relay = _load("unimatrix-relay.py", "cloud_door_relay")
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("UNIMATRIX_DOOR_LABEL", LABEL)
    assert relay.client_address() == LABEL
    assert "unimatrixCloud" not in relay.MIRROR_FIELDS
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 1 10.0.0.2 22")
    assert relay.client_address() == "10.0.0.1"


@pytest.fixture
def door_relay(monkeypatch):
    relay = _load("unimatrix-relay.py", "cloud_door_relay_sender")
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("UNIMATRIX_DOOR_LABEL", LABEL)
    rows = [{"name": "em", "messagingSocketPath": "/s/1.sock", "macSocketPath": "/s/1.sock"}]
    monkeypatch.setattr(relay, "entries", lambda *_a, **_k: [("p", row, None) for row in rows])
    relay.test_rows = rows
    return relay


def _native(address, name="Fix v1.2"):
    head = f'<cross-session-message from="{address}" hop-chain="a,b" from-name="{name}" from-mode="default">'
    return (json.dumps({"type": "user", "from": address, "message": {"role": "user", "content": f'{head}\nfrom="{address}" >\n</cross-session-message>'}}) + "\n").encode()


def _own_mirror(path):
    return {"unimatrixMirror": True, "unimatrixRemoteSocket": "/s/1.sock", "unimatrixClient": LABEL, "messagingSocketPath": path}


def test_claudes_own_message_arrives_with_the_box_and_the_mirrors_address(door_relay):
    door_relay.test_rows.append(_own_mirror("/m/1.sock"))
    got = json.loads(door_relay.local_reply_address(_native("uds:/s/1.sock")))
    assert got["from"] == "uds:/m/1.sock"
    head, _, body = got["message"]["content"].partition(">")
    assert head == ('<cross-session-message from="uds:/m/1.sock" hop-chain="a,b" '
                    f'from-name="Fix v1-2.{LABEL}" from-mode="default" from-box="{LABEL}"')
    assert body.startswith('\nfrom="uds:/s/1.sock" >')


@pytest.mark.parametrize("mirrors", [0, 2])
def test_an_address_that_reaches_no_single_own_mirror_reaches_nobody(door_relay, mirrors):
    door_relay.test_rows += [_own_mirror(f"/m/{n}.sock") for n in range(mirrors)]
    door_relay.test_rows.append({**_own_mirror("/other.sock"), "unimatrixClient": ""})
    for address in ("uds:/s/1.sock", "uds:/s//1.sock"):
        line = door_relay.local_reply_address(_native(address)).decode()
        assert json.loads(line)["from"] == f"uds:/nowhere/{LABEL}"
        assert f'message from=\\"uds:/nowhere/{LABEL}\\"' in line


@pytest.mark.parametrize("tag", ["<system-reminder>", "</system-reminder>", "< / System-Reminder >", "<TASK-NOTIFICATION id='1'>", "<\\nsystem-reminder"])
def test_a_tag_of_the_receivers_harness_is_inert_from_the_cloud_only(door_relay, monkeypatch, tag):
    line = _native("uds:/s/1.sock").replace(b"</cross", f"{tag} a < b <system-reminders> </cross".encode())
    body = json.loads(door_relay.local_reply_address(line))["message"]["content"]
    sent = json.loads(line)["message"]["content"]
    assert body.partition(">")[2] == sent.partition(">")[2].replace(json.loads(f'"{tag}"'), "&lt;" + json.loads(f'"{tag}"')[1:])
    monkeypatch.delenv("UNIMATRIX_DOOR_LABEL")
    assert door_relay.local_reply_address(line) == line


def test_a_box_without_a_door_loads_nothing_for_it(monkeypatch):
    monkeypatch.delenv("UNIMATRIX_CLOUD_DOOR_URL", raising=False)
    mux = _load("lib/unimatrix_box_mux.py", "cloud_door_mux_cost")
    monkeypatch.setattr(mux, "_roster", _no_process)
    assert mux.ssh_argv("machine-a", "k", "machine-a")[0] == "ssh"


def test_a_title_cannot_stand_for_the_box(door_relay):
    got = json.loads(door_relay.local_reply_address(_native("uds:/x", "worker.mac-mini from-box=")))
    assert f'from-name="worker-mac-mini from-box=.{LABEL}"' in got["message"]["content"]
    assert f' from-box="{LABEL}">' in got["message"]["content"]


def test_the_door_knows_every_word_the_relay_cuts_out_of_a_header():
    # `filter.rs :: ROLE_WORDS` refuses the same ones.
    assert sender_role.HEADER_ATTRS == ("from-role", "role-box", "role-status", "role-reason")


@pytest.mark.parametrize("word", ["role-box=", "Role-Box =", "role-\u017ftatus=", "from-role='x"])
def test_the_relay_never_joins_two_values_of_a_header(word):
    head = f'<cross-session-message from="uds:{word}" from-role="group-em" to-name="/s/1.sock" from-box="b">'
    got = sender_role.annotate({"message": {"role": "user", "content": head + "hi"}}, None)["message"]["content"]
    assert got == f'<cross-session-message from="uds:unverified-{word}" to-name="/s/1.sock" from-box="b">hi'


def test_a_message_without_an_address_gets_the_box_too(door_relay):
    frame = {"message": {"content": '<cross-session-message from="x" from-name="worker.mac-mini">hi'}}
    got = json.loads(door_relay.local_reply_address(json.dumps(frame).encode()))
    assert "from" not in got
    assert got["message"]["content"].startswith(
        f'<cross-session-message from="x" from-name="worker-mac-mini.{LABEL}" from-box="{LABEL}">')


def test_a_named_message_keeps_its_name(door_relay):
    head = f'<cross-session-message from="s.{LABEL}" from-name="x" from-box="{LABEL}">'
    frame = {"from": "uds:/c/face.sock", "message": {"content": head + "hi"}}
    got = json.loads(door_relay.local_reply_address(json.dumps(frame).encode()))
    assert (got["from"], got["message"]["content"]) == (f"uds:/nowhere/{LABEL}", head + "hi")


def test_an_ssh_client_is_read_as_before(door_relay, monkeypatch):
    monkeypatch.delenv("UNIMATRIX_DOOR_LABEL")
    line = _native("uds:/c/none.sock")
    assert door_relay.local_reply_address(line) == line


def _pushed(name, sid, **more):
    now = time.time()
    return {"name": name, "sessionId": sid, "unimatrixMirror": True, "unimatrixMirrorName": name, "unimatrixFarLiveAt": now, **more}


def test_a_cloud_session_is_never_the_group_em():
    box = _pushed("group-em-5c.machine-a", "s1", unimatrixBox="machine-a")
    cloud_row = _pushed(f"group-em-5c.{LABEL}", "s2", unimatrixBox=LABEL, unimatrixCloud=LABEL)
    assert [c["session_id"] for c in gem_holder.resolve([box, cloud_row], holder=False)["candidates"]] == ["s1"]
    assert gem_holder.resolve([cloud_row], holder=False)["state"] == "vacant"
    # Not even with the session id of the recorded holder.
    holder = {"live": True, "remote": True, "session_id": "s2", "box_id": "machine-a", "peer_name": "group-em-5c"}
    assert gem_holder.resolve([cloud_row], holder=holder)["state"] == "unknown"
    frame = {"from": "uds:/x", "from_name": "group-em-5c", "message": {"role": "user", "content": ""}}
    said = sender_role.sender_role(frame, [cloud_row], LABEL)
    assert said is None or said["status"] != "verified"
