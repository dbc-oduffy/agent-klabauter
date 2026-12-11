"""Mistral (Vibe) ghost rows: an ended Vibe session leaves the roster, and an unverified far Mistral row is never reachable or live.

Drives Router.refresh_discovered and Router.roster_rows over a tmp Vibe active dir and a tmp sessions registry.
No spawn, no network, no real settings home.
"""
import asyncio
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "vibe_ghost_router")
roster = _load("unimatrix-roster.py", "vibe_ghost_roster")
send = _load("unimatrix-send.py", "vibe_ghost_send")

SID = "2c1f0e6d-8a41-4c66-9b2e-00000000a777"
FAR_BOX = "machine-b"
REMOTE = "example-operator@192.168.0.198"
FAR_PID = 27171
UNVERIFIED_CELLS = ("no", "unverified")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path / "settings"))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe"))
    monkeypatch.setattr(router._contract(), "local_box", lambda: "mac-mini")
    monkeypatch.setattr(router._transport(), "endpoint_exists", lambda ep: True)


def _vibe():
    return router._core_module("adapters.vibe")


def _router(tmp_path):
    return router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                         endpoint_dir=tmp_path / "eps", codex_locks_dir=tmp_path / "codex" / "locks")


class _Face:
    """A registered face: the real Registration row on disk, no listener."""

    def __init__(self, reg):
        self.reg = reg

    def close(self):
        pass


def _install_face_spawner(monkeypatch, r, tmp_path):
    async def spawn(name):
        reg = router.Registration(name, str(tmp_path / f"{name}.sock"), str(tmp_path / "sessions"),
                                  vendor=r.peers[name]["vendor"], peer=r.peers[name], owner_start=r.owner_start or "x")
        reg.write()
        r.faces[name] = _Face(reg)

    monkeypatch.setattr(r, "_spawn_face", spawn)


def test_a_vibe_peer_whose_active_lock_is_removed_is_retired_and_leaves_roster_rows(tmp_path, monkeypatch):
    vibe = _vibe()
    monkeypatch.setattr(vibe._proc, "pid_alive", lambda pid: True)
    monkeypatch.setattr(vibe._proc, "agy_presence_held", lambda sid, presence_dir=None: True)
    lock = vibe._active_dir() / f"{SID}.lock.json"
    lock.parent.mkdir(parents=True)
    lock.write_text(json.dumps({"session_id": SID, "process_id": os.getpid()}), encoding="utf-8")
    (tmp_path / "sessions").mkdir()
    r = _router(tmp_path)
    r.owner_start = "x"
    _install_face_spawner(monkeypatch, r, tmp_path)

    asyncio.run(r.refresh_discovered())
    (name,) = r.peers
    assert r.peers[name]["vendor"] == "mistral"
    assert name in r.roster_rows()[0]

    lock.unlink()
    asyncio.run(r.refresh_discovered())
    reachable, rows = r.roster_rows()
    assert name not in r.peers and name not in r.faces
    assert name not in reachable and all(row["name"] != name for row in rows)
    assert not list((tmp_path / "sessions").glob("*.json")), "the retired face's registry row survives"


def _far_mistral(name="peer-vibe-27171", *, live_at=None, mirror=True) -> dict:
    """A far roster row or relay mirror shaped like ~/.claude/sessions/27171.*.json for a Vibe face on another box."""
    row = {"pid": os.getpid(), "name": name, "vendor": "mistral", "sessionId": f"peer-{name}-{FAR_PID}",
           "startedAt": 1, "unimatrixBox": FAR_BOX, "box": FAR_BOX, "farPid": FAR_PID,
           "unimatrixRemote": REMOTE, "messagingSocketPath": f"/tmp/cc-socks/mirror-{name}.sock",
           **roster.supervisor_fields(), **roster.far_seen_fields()}
    if mirror:
        row.update(unimatrixMirror=True, unimatrixClient="far-relay")
    if live_at is not None:
        row["unimatrixFarLiveAt"] = live_at
    return row


def _surfaces(tmp_path, row) -> dict:
    sessions = tmp_path / "sessions"
    sessions.mkdir(exist_ok=True)
    (sessions / f"{row['name']}.json").write_text(json.dumps(row), encoding="utf-8")
    reachable, rows = _router(tmp_path).roster_rows()
    agent = next((x for x in rows if x["name"] == row["name"]), None)
    probed = agent or {"name": row["name"], "vendor": row["vendor"], "box": FAR_BOX, "this_box": False}
    return {"reachable": row["name"] in reachable, "alive": send._alive_cell(probed)}


@pytest.mark.parametrize("mirror", [True, False])
def test_a_far_mistral_row_without_verified_origin_liveness_is_not_reachable(tmp_path, mirror):
    got = _surfaces(tmp_path, _far_mistral(mirror=mirror))
    assert got["reachable"] is False


@pytest.mark.parametrize("mirror", [True, False])
def test_a_far_mistral_row_without_verified_origin_liveness_never_reads_live(tmp_path, mirror):
    assert _surfaces(tmp_path, _far_mistral(mirror=mirror))["alive"] in UNVERIFIED_CELLS


def test_a_far_mistral_row_with_a_fresh_origin_liveness_stamp_stays_reachable_and_alive_unknown(tmp_path):
    got = _surfaces(tmp_path, _far_mistral(live_at=time.time()))
    assert got["reachable"] is True and got["alive"] == "unknown"


def test_a_roster_sighting_alone_does_not_stamp_a_mistral_row():
    assert roster.far_live_fields({"vendor": "mistral"}, {"vendor": "mistral"}) == {}
    assert roster.far_live_fields({"vendor": "vibe"}) == {}


def test_an_unstamped_far_mistral_row_built_from_a_sighting_is_not_alive_unknown(tmp_path):
    row = _far_mistral()
    row.update(roster.far_live_fields(row, row))
    assert _surfaces(tmp_path, row)["alive"] != "unknown"


def _lock(vibe, sid, tmp_path):
    lock = vibe._active_dir() / f"{sid}.lock.json"
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text(json.dumps({"session_id": sid, "process_id": os.getpid()}), encoding="utf-8")


def _live_pid(monkeypatch):
    vibe = _vibe()
    monkeypatch.setattr(vibe._proc, "pid_alive", lambda pid: True)
    monkeypatch.setattr(vibe._proc, "agy_presence_held", lambda sid, presence_dir=None: True)
    return vibe


def test_a_this_box_vibe_row_whose_lock_pid_lives_but_fails_root_live_prints_alive_unknown(tmp_path, monkeypatch):
    vibe = _live_pid(monkeypatch)
    _lock(vibe, SID, tmp_path)
    monkeypatch.setattr(vibe, "root_live", lambda sid: False)
    row = {"name": "vibe-x", "vendor": "mistral", "this_box": True, "box": "mac-mini", "target": SID}
    assert send._alive_cell(row) == "unknown"


def test_a_this_box_vibe_row_the_relay_would_accept_prints_alive_yes(tmp_path, monkeypatch):
    vibe = _live_pid(monkeypatch)
    _lock(vibe, SID, tmp_path)
    assert vibe.root_live(SID) is True
    row = {"name": "vibe-x", "vendor": "mistral", "this_box": True, "box": "mac-mini", "target": SID}
    assert send._alive_cell(row) == "yes"


def test_a_this_box_vibe_row_with_a_dead_lock_pid_prints_alive_no_never_yes(tmp_path, monkeypatch):
    vibe = _vibe()
    monkeypatch.setattr(vibe._proc, "pid_alive", lambda pid: False)
    _lock(vibe, SID, tmp_path)
    row = {"name": "vibe-x", "vendor": "mistral", "this_box": True, "box": "mac-mini", "target": SID}
    assert send._alive_cell(row) == "no"
