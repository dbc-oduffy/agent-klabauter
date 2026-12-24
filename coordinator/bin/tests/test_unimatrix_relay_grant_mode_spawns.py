"""Behavior pins for the unimatrix relay `grant` mode."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [pytest.mark.complete, pytest.mark.spawns_process, pytest.mark.cadence]

BIN = Path(__file__).resolve().parents[1]
RELAY = BIN / "unimatrix-relay.py"


def envelope(**over):
    env = {"issuer_box_id": "box-a", "grantee_session_id": "sess1", "grantee_box_id": "box-b", "note": "suite run",
           "issued_at": "2026-11-05T10:00:00Z", "expires_at": "2026-11-05T11:00:00Z",
           "scope_root": "/repo"}
    env.update(over)
    return env


CMD = "grant box-b:sess1 'suite run' 60 /repo"


def run_relay(cmd, cwd, stdin="", *args):
    env = {**os.environ, "SSH_ORIGINAL_COMMAND": cmd,
           "COORDINATOR_SETTINGS_HOME": str(cwd / "home")}
    return subprocess.run([sys.executable, str(RELAY), *args], cwd=cwd, env=env, input=stdin,
                          capture_output=True, text=True, timeout=30)


def test_grant_mode_accepted_from_foreign_cwd_and_refuses_unsigned(tmp_path):
    # An envelope with no pinned issuer key must be refused by the engine, not by `usage:`.
    p = run_relay(CMD, tmp_path, json.dumps(envelope()) + "\n", "--peer", "box-a")
    assert "usage:" not in p.stderr
    assert p.returncode == 1
    reply = json.loads(p.stdout)
    assert reply["ok"] is False and reply["reason"] not in ("no_peer", "issuer_not_peer")


def test_malformed_grant_exits_with_usage(tmp_path):
    p = run_relay("grant only-one", tmp_path)
    assert p.returncode != 0 and "usage:" in p.stderr and "grant" in p.stderr


# A box with coordinator_core installed in site-packages still resolves the engine under `-I`;
# the launcher makes `import coordinator_core` fail so the relay takes its door path everywhere.
NO_ENGINE_LAUNCHER = (
    "import os, runpy, sys\n"
    "class _NoEngine:\n"
    "    def find_spec(self, name, path=None, target=None):\n"
    "        if name.split('.')[0] == 'coordinator_core':\n"
    "            raise ModuleNotFoundError(name)\n"
    "sys.meta_path.insert(0, _NoEngine())\n"
    "sys.argv = sys.argv[1:]\n"
    "sys.path.insert(0, os.path.dirname(sys.argv[0]))\n"
    "runpy.run_path(sys.argv[0], run_name='__main__')\n")


def run_isolated_relay(tmp_path, door_body):
    """Run a copy of the relay with its `_unimatrix/` under `-I`: no engine, no lib/, a stub door."""
    shutil.copy(RELAY, tmp_path / "unimatrix-relay.py")
    shutil.copytree(BIN / "_unimatrix", tmp_path / "_unimatrix", ignore=shutil.ignore_patterns("__pycache__"))
    home = tmp_path / "home"
    if door_body is not None:
        door = home / "bin" / "coordinator-invoke"
        door.parent.mkdir(parents=True)
        door.write_text(door_body)
        door.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONPATH", "COORDINATOR_ENGINE_ROOT", "COORDINATOR_ENGINE_SOURCE_ROOT")}
    env.update(SSH_ORIGINAL_COMMAND=CMD, COORDINATOR_SETTINGS_HOME=str(home))
    return subprocess.run([sys.executable, "-I", "-c", NO_ENGINE_LAUNCHER, str(tmp_path / "unimatrix-relay.py"),
                           "--peer", "box-a"], cwd=tmp_path,
                          env=env, input=json.dumps(envelope()) + "\n", capture_output=True,
                          text=True, timeout=30)


@pytest.mark.skipif(os.name == "nt", reason="stub door is a posix shell script")
@pytest.mark.parametrize("door,ok,reason", [
    ("#!/bin/sh\necho '{\"result\": {\"ok\": true}}'\n", True, None),
    ("#!/bin/sh\necho '{\"result\": {\"ok\": false, \"reason\": \"bad_signature\"}}'\nexit 1\n",
     False, "bad_signature"),
    (None, False, "door_unavailable:FileNotFoundError"),
    ("#!/bin/sh\necho 'not json'\n", False, "door_bad_reply"),
    ("#!/bin/sh\necho '{\"jsonrpc\": \"2.0\", \"error\": {}}'\n", False, "door_bad_reply"),
])
def test_relay_without_engine_replies_through_the_door(tmp_path, door, ok, reason):
    p = run_isolated_relay(tmp_path, door)
    assert "Traceback" not in p.stderr
    reply = json.loads(p.stdout)
    assert reply["ok"] is ok
    if reason:
        assert reply["reason"] == reason


def _signed_membership(tmp_path):
    """A real signed one-member snapshot adopted under tmp_path/held; returns (membership lib, home, member key body)."""
    import importlib.util

    def lib(name):
        spec = importlib.util.spec_from_file_location(name.replace("-", "_") + "_spawns", BIN / f"{name}.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    m, home = lib("unimatrix-membership"), tmp_path / "held"
    keys = {}
    for n in ("signer", "machine-a"):
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / n)], check=True, capture_output=True)
        keys[n] = (tmp_path / n, Path(str(tmp_path / n) + ".pub").read_text().strip())
    m.write_pin(home, keys["signer"][1])
    member = {"box": "Machine-a", "host": "machine-a.local", "user": "me", "relay_pub": keys["machine-a"][1], "from_cidrs": []}
    snap = m.next_snapshot(None, {"op": "join", "member": member})
    sig = m.FakeSigner(keys["signer"][0], environ={}).sign(m.canonical_bytes(snap))
    m.adopt(home, snap, sig, notifier=lambda h, e: None)
    return m, home, keys["machine-a"][1].split()[1]


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen required")
def test_peer_accepts_spawns_once_on_a_verification_cache_miss_and_never_on_a_hit(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location("unimatrix_relay_spawns", RELAY)
    relay = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(relay)
    m, home, body = _signed_membership(tmp_path)
    relay.load_membership = lambda: m
    keys_file = tmp_path / "authorized_keys"
    keys_file.write_text(f'restrict,command="python /x/unimatrix-relay.py --peer stale-pin" ssh-ed25519 {body} unimatrix\n')
    spawned = []

    def counting(cmd, *a, **kw):
        spawned.append(cmd[0])
        return subprocess.run(cmd, *a, **kw)

    assert relay.peer_accepts("Machine-a", "machine-a", home=home, authorized_keys=keys_file, run=counting) is True
    assert spawned == []
    (home / "unimatrix" / "membership" / "verified.json").unlink()
    assert relay.peer_accepts("stale-pin", "Machine-a", home=home, authorized_keys=keys_file, run=counting) is True
    assert len(spawned) == 1
    assert relay.peer_accepts("stale-pin", "Machine-a", home=home, authorized_keys=keys_file, run=counting) is True
    assert len(spawned) == 1
    assert relay.peer_accepts("stale-pin", "mallory", home=home, authorized_keys=keys_file, run=counting) is False
    assert len(spawned) == 1


def test_main_runs_keypin_under_the_forced_command_peer(tmp_path):
    env = {k: v for k, v in os.environ.items() if k != "SSH_ORIGINAL_COMMAND"}
    env.update(SSH_ORIGINAL_COMMAND="keypin box-a", COORDINATOR_SETTINGS_HOME=str(tmp_path))
    line = json.dumps({"box_id": "box-a", "key_b64": "a2V5"}) + "\n"
    no_peer = subprocess.run([sys.executable, str(RELAY)], env=env, input=line, capture_output=True, text=True, timeout=60)
    assert json.loads(no_peer.stdout)["reason"] == "no_peer" and no_peer.returncode == 1
    wrong = subprocess.run([sys.executable, str(RELAY), "--peer", "box-b"], env=env, input=line,
                           capture_output=True, text=True, timeout=60)
    assert json.loads(wrong.stdout)["reason"] == "issuer_not_peer" and wrong.returncode == 1
