"""End to end: an SSH engine roll handed to a desktop-session process through the login agent's pass.

Seams: engine-roll-request (the caller's `.request` file), serve-requests-spawn (autolink's
`serve_engine_rolls` starting a real `engine_roll.py --serve-requests` child) and engine-roll-result
(the `.result` the caller prints). Only `desktop_session_refused` and `launchctl` are faked; the clone the
child resolves holds a launcher that swaps `roll` and its front-door wait for canned results, so no real
engine is touched.
"""
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[3]
BIN = REPO / "coordinator" / "bin"

LAUNCHER = '''\
import json, os, sys
sys.path.insert(0, {repo!r})
from coordinator_core.ops.ceremony import detached_spawn
from coordinator_core.warm import engine_roll

CANNED = json.loads(os.environ["ENGINE_ROLL_E2E_CANNED"])
engine_roll.roll = lambda clone, now=False: {{**CANNED, "rolled_by_pid": os.getpid()}}
engine_roll.wait_for_front_door = lambda clone: 0.0
detached_spawn.desktop_session_refused = lambda: False
sys.exit(engine_roll.main(sys.argv[1:]))
'''


def _load_autolink():
    spec = importlib.util.spec_from_file_location("unimatrix_autolink_e2e", BIN / "unimatrix-autolink.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "machine-local").mkdir(parents=True)
    clone = tmp_path / "clone"
    (clone / "coordinator" / "bin").mkdir(parents=True)
    warm = clone / "coordinator_core" / "warm"
    warm.mkdir(parents=True)
    (warm / "engine_roll.py").write_text(LAUNCHER.format(repo=str(REPO)), encoding="utf-8")
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))

    from coordinator_core.ops.ceremony import detached_spawn
    from coordinator_core.warm import roll_request

    monkeypatch.setattr(detached_spawn, "desktop_session_refused", lambda: True)
    al = _load_autolink()
    monkeypatch.setattr(al, "pinned_python", lambda roster: sys.executable)
    monkeypatch.setattr(al, "machine_local_value", lambda roster, name, run=None: "")
    roster = SimpleNamespace(delivery_settings_home=lambda: home, settings_home=lambda: home)
    return SimpleNamespace(home=home, clone=clone, al=al, roster=roster, roll_request=roll_request)


def _login_agent_pass(box, monkeypatch):
    """The faked launchctl kickstart runs autolink's real spawn step, as the login agent's pass would."""
    spawned = []

    def kickstart(label):
        assert label == "com.unimatrix.autolink"
        spawned.append(
            box.al.serve_engine_rolls(box.roster, box.al.detached, lambda h: box.clone / "coordinator" / "bin")
        )

    monkeypatch.setattr(box.roll_request, "_launchctl_kickstart", kickstart)
    return spawned


def _call_caller(box, capsys):
    from coordinator_core.warm import engine_roll

    rc = engine_roll.main(["--clone", str(box.clone), "--now"])
    out = capsys.readouterr().out.strip().splitlines()[-1]
    return rc, json.loads(out)


def test_a_successful_roll_is_printed_with_performed_by_and_exits_zero(box, monkeypatch, capsys):
    monkeypatch.setenv("ENGINE_ROLL_E2E_CANNED", json.dumps({"clone": str(box.clone), "outcome": "rolled", "ok": True}))
    spawned = _login_agent_pass(box, monkeypatch)
    rc, payload = _call_caller(box, capsys)
    assert spawned == [True]
    assert rc == 0
    assert payload["outcome"] == "rolled" and payload["ok"] is True
    assert payload["performed_by"] == "desktop-session"
    assert payload["rolled_by_pid"] != os.getpid()
    assert not list((box.home / "machine-local" / "engine-roll-requests").glob("*.request"))


def test_a_failed_roll_is_printed_unchanged_and_exits_one(box, monkeypatch, capsys):
    canned = {"clone": str(box.clone), "outcome": "roll_failed", "ok": False, "reason": "fast-forward refused"}
    monkeypatch.setenv("ENGINE_ROLL_E2E_CANNED", json.dumps(canned))
    _login_agent_pass(box, monkeypatch)
    rc, payload = _call_caller(box, capsys)
    assert rc == 1
    assert payload["outcome"] == "roll_failed" and payload["ok"] is False
    assert payload["reason"] == "fast-forward refused"
    assert payload["performed_by"] == "desktop-session"
    assert payload["rolled_by_pid"] != os.getpid()


def test_nothing_took_it_says_so_exits_one_and_leaves_no_request(box, monkeypatch, capsys):
    monkeypatch.setenv("ENGINE_ROLL_E2E_CANNED", json.dumps({"outcome": "rolled", "ok": True}))
    monkeypatch.setattr(box.roll_request, "_launchctl_kickstart", lambda label: None)
    monkeypatch.setattr(box.roll_request, "TAKE_BOUND_SECS", 1.5)
    rc, payload = _call_caller(box, capsys)
    assert rc == 1
    assert payload["outcome"] == "roll_needs_desktop_session" and payload["ok"] is False
    assert "nothing in the desktop session took the request" in payload["reason"]
    assert "performed_by" not in payload
    assert not list((box.home / "machine-local" / "engine-roll-requests").glob("*.request"))
