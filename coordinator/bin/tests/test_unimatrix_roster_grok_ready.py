"""A bare grok session with no agent-mail listener is never listed ready: roster marks it, --list shows queued-only."""
import importlib.util
import json
import os
import socket
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
SID_BARE = "01a236c9-bb02-7d83-b2ff-ccee94610a74"
SID_LIVE = "01a236ca-23af-7572-ae48-29fccce01b3c"


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    sys.path.insert(0, str(BIN))
    roster = _load("unimatrix-roster.py", "unimatrix_roster_grok_ready")
    send = _load("unimatrix-send.py", "unimatrix_send_grok_ready")
    grok = roster._core_module("adapters.grok")
    monkeypatch.setattr(grok, "grok_home", lambda: tmp_path / "grok")
    monkeypatch.setattr(grok, "native_session_kind", lambda *a, **k: "headless")
    home = tmp_path / "grok"
    home.mkdir()
    me = os.getpid()
    (home / "active_sessions.json").write_text(json.dumps([
        {"session_id": SID_BARE, "pid": me, "cwd": "/x/example-retrieval-repo"},
        {"session_id": SID_LIVE, "pid": os.getppid(), "cwd": "/x/example-retrieval-repo-ue-addon"}]), encoding="utf-8")
    monkeypatch.setattr(grok, "native_subagent", lambda *a, **k: False)
    monkeypatch.setattr(grok, "_worker_pid", lambda pid: False)
    return roster, send, grok, home


def _listen(home, sid):
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(16)
    root = home / "unimatrix-inbox" / sid
    root.mkdir(parents=True)
    (root / "listener.json").write_text(json.dumps({"port": srv.getsockname()[1], "token": "t"}), encoding="utf-8")
    return srv


def test_a_registry_session_without_listener_json_has_no_listener(world):
    roster, _, _, _ = world
    assert roster.grok_name_listening("grok-example-retrieval-repo") is False
    assert roster.grok_listening({"name": "grok-example-retrieval-repo", "vendor": "grok"}) is False
    assert roster.receive_state({"name": "grok-example-retrieval-repo", "vendor": "grok"}) == (False, "no_listener")


def test_a_session_with_an_accepting_listener_is_receivable(world):
    roster, _, _, home = world
    srv = _listen(home, SID_LIVE)
    try:
        assert roster.grok_name_listening("grok-example-retrieval-repo-ue-addon") is True
        assert roster.receive_state({"name": "grok-example-retrieval-repo-ue-addon", "vendor": "grok"}) == (True, None)
    finally:
        srv.close()


def test_a_listener_file_with_a_dead_port_is_no_listener(world):
    roster, _, _, home = world
    srv = _listen(home, SID_BARE)
    srv.close()
    assert roster.grok_name_listening("grok-example-retrieval-repo") is False


def test_an_unknown_name_has_no_verdict(world):
    roster, _, _, _ = world
    assert roster.grok_name_listening("grok-nobody") is None
    assert roster.grok_listening({"name": "grok-nobody", "vendor": "grok"}) is None


def test_a_far_mirror_row_gets_no_local_verdict(world):
    roster, _, _, _ = world
    assert roster.grok_listening({"name": "grok-example-retrieval-repo", "vendor": "grok", "unimatrixRemote": "machine-a"}) is None


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp):
        self.resp = resp

    def endpoint_path(self, seed, d=None):
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


def test_list_prints_queued_only_for_a_listener_less_grok_and_ready_for_a_listening_one(world, monkeypatch, capsys):
    roster, send, _, home = world
    srv = _listen(home, SID_LIVE)
    try:
        agents = [{"name": "grok-example-retrieval-repo", "box": "mac", "vendor": "grok", "this_box": True},
                  {"name": "grok-example-retrieval-repo-ue-addon", "box": "mac", "vendor": "grok", "this_box": True}]
        resp = {"ok": True, "peers": [a["name"] for a in agents], "reachable": [a["name"] for a in agents],
                "agents": agents}
        monkeypatch.setattr(send, "_router", lambda: _Router(resp))
        real = send._sibling
        monkeypatch.setattr(send, "_sibling", lambda f, m, *a, **k: roster if f == "unimatrix-roster.py" else real(f, m))
        assert send.main(["--list"]) == 0
        rows = {r.split("\t")[0]: r.split("\t")[4] for r in capsys.readouterr().out.split("\n")[1:] if "\t" in r}
        assert rows == {"grok-example-retrieval-repo": "queued-only", "grok-example-retrieval-repo-ue-addon": "ready"}
    finally:
        srv.close()


def test_queued_only_never_applies_to_a_far_or_non_grok_row(world, monkeypatch):
    roster, send, _, _ = world
    monkeypatch.setattr(send, "_sibling", lambda f, m, *a, **k: roster)
    own = {"vendor": "grok", "this_box": True, "box": "mac"}
    assert send._grok_queued_only("grok-example-retrieval-repo", own, "mac") is True
    assert send._grok_queued_only("grok-example-retrieval-repo", {**own, "this_box": False}, "mac") is False
    assert send._grok_queued_only("grok-example-retrieval-repo", own, "machine-a") is False
    assert send._grok_queued_only("grok-example-retrieval-repo", {**own, "vendor": "codex"}, "mac") is False


def _same_process(home):
    (home / "active_sessions.json").write_text(json.dumps([
        {"session_id": SID_LIVE, "pid": os.getpid(), "cwd": "/x/example-retrieval-repo"},
        {"session_id": SID_BARE, "pid": os.getpid(), "cwd": "/x/example-retrieval-repo"}]), encoding="utf-8")


def test_a_second_session_in_one_process_receives_through_the_first_ones_listener(world):
    roster, _, grok, home = world
    _same_process(home)
    inbox = grok.AgentInbox(home, SID_LIVE).start()
    try:
        assert roster.grok_name_listening("grok-example-retrieval-repo-2") is True
        assert grok.post_agent_mail(home, SID_BARE, "hello two")["written"] is True
    finally:
        inbox.stop()
    assert "hello two" in grok.offer_mail(home, SID_BARE, "p1")


def test_mail_queued_under_a_listenerless_id_is_read_at_the_next_stop_once(world, monkeypatch, tmp_path):
    _, _, grok, home = world
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    _same_process(home)
    queued = grok.post_agent_mail(home, SID_BARE, "waited")
    assert queued["queued"] is True and str(home / "unimatrix-inbox" / SID_BARE) in queued["custody"]
    assert "waited" in grok.offer_mail(home, SID_BARE, "p1")
    assert grok.confirm_started(home, SID_BARE, "p1", True) == [queued["msg_id"]]
    assert grok.offer_mail(home, SID_BARE, "p1") is None


def test_a_listener_of_another_process_never_takes_the_mail(world):
    _, _, grok, home = world
    (home / "active_sessions.json").write_text(json.dumps([
        {"session_id": SID_LIVE, "pid": os.getppid(), "cwd": "/x/a"},
        {"session_id": SID_BARE, "pid": os.getpid(), "cwd": "/x/a"}]), encoding="utf-8")
    srv = _listen(home, SID_LIVE)
    try:
        assert grok.listening_root(home, SID_BARE) is None
        assert grok.post_agent_mail(home, SID_BARE, "mine")["queued"] is True
    finally:
        srv.close()
