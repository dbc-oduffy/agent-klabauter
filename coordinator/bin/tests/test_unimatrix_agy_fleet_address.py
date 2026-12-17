"""Unit tests for Agy fleet-address registration, alias projection, and pretool sender matching."""
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BIN))

from _unimatrix import protocol  # noqa: E402

pytestmark = pytest.mark.complete

CONV_UUID = "fb4f51a3-0211-4444-8888-abcdef012345"


def _load(name: str):
    path = BIN / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_host_session(settings_dir: Path, conv: str, name: str, cwd: str | None = None) -> None:
    row = {
        "schema_version": 1,
        "provider": "agy",
        "session_id": conv,
        "address_version": 1,
        "name": name,
        "box": "machine-b",
    }
    if cwd is not None:
        row["cwd"] = cwd
    target = settings_dir / "host-sessions" / "agy" / f"{conv}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(row), encoding="utf-8")


def _write_leg(legs_dir: Path, conv: str, **extra) -> None:
    legs_dir.mkdir(parents=True, exist_ok=True)
    rec = {
        "pid": os.getpid(),
        "conversation": conv,
        "endpoint": "x",
        "ls_address": "y",
        "agy_pid": os.getpid(),
        **extra,
    }
    (legs_dir / f"{conv}.json").write_text(json.dumps(rec), encoding="utf-8")


@pytest.mark.parametrize("mode", ["live", "pending"])
def test_load_leg_peers_uses_registered_agy_name_and_emits_legacy_aliases(tmp_path, monkeypatch, mode):
    pr = _load("unimatrix-peer-router")
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setattr(pr._contract(), "local_box", lambda: "machine-b")

    repo = tmp_path / "agent-klabauter"
    (repo / ".git").mkdir(parents=True)
    _write_host_session(settings, CONV_UUID, "agent-klabauter-agy-01-machine-b", cwd=str(repo))

    legs = tmp_path / "legs"
    extra = {"mode": "pending", "spooled": True} if mode == "pending" else {}
    _write_leg(legs, CONV_UUID, procStart=pr._roster().proc_start(os.getpid()), **extra)

    short = hashlib.sha256(CONV_UUID.encode()).hexdigest()[:10]
    expected_sess_alias = f"agy-session-{short}-on-machine-b"
    expected_repo_alias = f"agy-agent-klabauter-{short}-on-machine-b"

    if mode == "live":
        peers = pr.load_leg_peers(legs)
        assert len(peers) == 1
        peer = peers[0]
    else:
        pending = {}
        peers = pr.load_leg_peers(legs, pending_out=pending)
        assert peers == []
        assert list(pending) == ["agent-klabauter-agy-01-machine-b"]
        peer = pending["agent-klabauter-agy-01-machine-b"]

    assert peer["name"] == "agent-klabauter-agy-01-machine-b"
    assert peer["vendor"] == "agy"
    assert peer["target"] == CONV_UUID
    assert peer["cwd"] == str(repo)
    assert expected_sess_alias in peer["aliases"]
    assert expected_repo_alias in peer["aliases"]


def test_projected_addresses_projects_agy_uuid_and_legacy_aliases():
    short = hashlib.sha256(CONV_UUID.encode()).hexdigest()[:10]
    legacy_alias = f"agy-session-{short}-on-machine-b"
    row = {
        "name": "agent-klabauter-agy-01-machine-b",
        "vendor": "agy",
        "target": CONV_UUID,
        "aliases": [legacy_alias],
    }
    projected = protocol.projected_addresses(row)
    assert CONV_UUID in projected
    assert legacy_alias in projected


def test_pretool_sender_re_matches_bare_and_from_prefixes():
    pretool = _load("unimatrix-agy-hook-pretool")
    m1 = pretool.SENDER_RE.match("[agy-session-fb4f51a302-on-machine-b] hi")
    assert m1 is not None
    assert (m1.group(1) or m1.group(2)) == "agy-session-fb4f51a302-on-machine-b"

    m2 = pretool.SENDER_RE.match("[from peer on box] hi")
    assert m2 is not None
    assert (m2.group(1) or m2.group(2)) == "peer"


def test_pre_invocation_reply_heals_em_pending_leg_cwd_without_spawning(tmp_path, monkeypatch):
    settings = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(settings))
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:8767")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "secret-token")

    conv_dir = tmp_path / "conversations"
    conv_dir.mkdir()
    con = sqlite3.connect(conv_dir / f"{CONV_UUID}.db")
    con.execute("CREATE TABLE gen_metadata (idx INTEGER, data BLOB)")
    con.execute("INSERT INTO gen_metadata VALUES (0, ?)", (b"\x0a\x03model",))
    con.commit()
    con.close()
    monkeypatch.setenv("UNIMATRIX_AGY_CONVERSATIONS_DIR", str(conv_dir))

    legs_dir = settings / "unimatrix" / "agy-legs"
    _write_leg(legs_dir, CONV_UUID, mode="pending", spooled=True, cwd=None)
    leg_path = legs_dir / f"{CONV_UUID}.json"

    repo = tmp_path / "agent-klabauter"
    repo.mkdir()

    pretool = _load("unimatrix-agy-hook-pretool")
    sess = pretool.load_sibling("unimatrix-agy-hook-sessionstart")
    ext_calls = []
    bind_calls = []
    monkeypatch.setattr(
        sess,
        "register_external_session",
        lambda conv, cwd, record, engine_root=None: ext_calls.append((conv, cwd, record, engine_root)) or True,
    )
    monkeypatch.setattr(sess, "bind_peer", lambda conv, record: bind_calls.append((conv, record)) or "added")
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("spawned"))

    pretool.pre_invocation_reply({"conversationId": CONV_UUID, "cwd": str(repo)})

    healed = json.loads(leg_path.read_text(encoding="utf-8"))
    assert healed["cwd"] == str(repo)
    assert healed["mode"] == "pending"
    assert healed["spooled"] is True
    assert ext_calls == [(CONV_UUID, str(repo), leg_path, None)]
    assert bind_calls == [(CONV_UUID, leg_path)]
