"""A far Grok row lists with the receive state its own box stamped, never `session` / `-` and never a far-side default."""
import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
REMOTE = "example-operator@gipsy"


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Router:
    ROUTER_ENDPOINT_SEED = "x"

    def __init__(self, resp):
        self.resp = resp

    def endpoint_path(self, seed, d=None):
        return "ctl"

    def request_line(self, ctl, req):
        return self.resp


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "grok"))
    sys.path.insert(0, str(BIN))
    roster = _load("unimatrix-roster.py", "unimatrix_roster_far_grok_state")
    send = _load("unimatrix-send.py", "unimatrix_send_far_grok_state")
    sess = tmp_path / "sessions"
    sess.mkdir()
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sess))
    real = send._sibling
    monkeypatch.setattr(send, "_sibling", lambda f, m, *a, **k: roster if f == "unimatrix-roster.py" else real(f, m))
    cfg = SimpleNamespace(remote=REMOTE)
    return roster, send, sess, cfg


def _far_grok_entry(**extra):
    return {"pid": 4242, "name": "grok-example-repo", "vendor": "grok", "status": "idle", "box": "gipsy",
            "sessionId": "peer-grok-example", "pidDomain": "win32:gipsy", "unimatrixRouterPid": 4000,
            "messagingSocketPath": "\\\\.\\pipe\\LOCAL\\cc-msg-" + "ab" * 16, **extra}


def _mirror(roster, cfg, entry):
    d = roster.mirror_record({"entry": entry, "key_name": "", "key": ""}, cfg, None, {}, "")
    d.update(pid=os.getpid(), unimatrixFarSeen=int(time.time() * 1000) - 3000)
    return d


def _list(send, sess, d, capsys, monkeypatch):
    (sess / f"{d['pid']}.json").write_text(json.dumps(d), encoding="utf-8")
    resp = {"ok": True, "peers": [], "reachable": [d["name"]], "agents": [
        {"name": d["name"], "box": "gipsy", "vendor": "grok", "this_box": False}]}
    monkeypatch.setattr(send, "_router", lambda: _Router(resp))
    assert send.main(["--list"]) == 0
    rows = [r.split("\t") for r in capsys.readouterr().out.split("\n")[1:] if "\t" in r]
    return next(r for r in rows if r[0] == d["name"])


def test_far_grok_idle_on_its_own_box_lists_ready_with_a_real_alive_cell(world, capsys, monkeypatch):
    roster, send, sess, cfg = world
    d = _mirror(roster, cfg, _far_grok_entry(canReceive=True))
    assert d["canReceive"] is True
    row = _list(send, sess, d, capsys, monkeypatch)
    assert row[4] == "ready" and row[4] != "session"
    assert row[5].startswith("seen ") and row[5] != "-"


def test_far_grok_without_a_listener_lists_queued_only(world, capsys, monkeypatch):
    roster, send, sess, cfg = world
    d = _mirror(roster, cfg, _far_grok_entry(canReceive=False, receiveReason="no_listener"))
    assert _list(send, sess, d, capsys, monkeypatch)[4] == "queued-only"


def test_far_grok_with_no_stamped_state_gets_no_placeholder(world, capsys, monkeypatch):
    roster, send, sess, cfg = world
    d = _mirror(roster, cfg, _far_grok_entry())
    assert "canReceive" not in d and "receiveReason" not in d
    assert _list(send, sess, d, capsys, monkeypatch)[4] == "session"


def test_a_near_verdict_never_overrides_the_far_boxs_stamp(world):
    roster, _, _, cfg = world
    ident = roster.mirror_identity(_far_grok_entry(canReceive=False, receiveReason="no_listener"), REMOTE)
    assert ident["canReceive"] is False and ident["receiveReason"] == "no_listener"
