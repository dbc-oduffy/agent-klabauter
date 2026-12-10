"""`--list` names a relay-pushed mirror only while the box's peer_roster snapshot still holds its far session.

A push-only mirror carries a fresh `unimatrixFarLiveAt` that the far relay re-stamps while the relay process
lives, so `roster_rows` listed example-game-repo-39 as alive while `session.peer_roster` showed only 0b. Hop pinned:
router `roster_rows` against `remote_roster.read_snapshot`, the verdict peer_roster publishes per box.
"""
import importlib.util
import os
import time
from pathlib import Path

import pytest

from coordinator_core.group_em import remote_roster

pytestmark = pytest.mark.spawns_process

BIN = Path(__file__).resolve().parents[1]
BOX = "machine-a"
DEAD, DEAD_SID = "example-game-workbench-repo-39", "39aaaaaa-0000-4000-8000-000000000039"
ALIVE, ALIVE_SID = "example-game-workbench-repo-0b", "0baaaaaa-0000-4000-8000-00000000000b"


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "liveness_agreement_router")


def mirror(tmp_path, name, sid):
    """A relay-pushed mirror row stamped live by the far relay just now."""
    sock = tmp_path / f"{name}.sock"
    sock.write_text("")
    return {"pid": os.getpid(), "name": name, "sessionId": sid, "vendor": "claude", "unimatrixMirror": True,
            "box": BOX, "messagingSocketPath": str(sock), "unimatrixFarLiveAt": time.time()}


def far_row(name, sid):
    return {"session_id": sid, "name": name, "cwd": "/far/repo", "status": "idle", "address": None,
            "role": "em", "headless": False}


@pytest.fixture
def listing(tmp_path, monkeypatch):
    """`listed(snapshots)`: the names `roster_rows` lists for the two mirrors when the box publishes `snapshots`."""
    hub = router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                        endpoint_dir=tmp_path / "eps")
    rows = [mirror(tmp_path, DEAD, DEAD_SID), mirror(tmp_path, ALIVE, ALIVE_SID)]

    def listed(snapshots):
        monkeypatch.setattr(remote_roster, "read_snapshot", lambda *args, **kwargs: snapshots)
        names, _ = hub.roster_rows(snapshot=(rows, rows))
        return set(names)

    return listed


def test_a_mirror_whose_far_session_is_absent_from_the_box_snapshot_is_not_listed(listing):
    published = {BOX: {"reachable": True, "sessions": [far_row(ALIVE, ALIVE_SID)]}}
    assert listing(published) == {ALIVE}


def test_a_mirror_the_box_snapshot_holds_is_listed(listing):
    published = {BOX: {"reachable": True, "sessions": [far_row(ALIVE, ALIVE_SID), far_row(DEAD, DEAD_SID)]}}
    assert listing(published) == {ALIVE, DEAD}


def test_an_unreachable_box_snapshot_keeps_the_fresh_stamped_mirrors_listed(listing):
    published = {BOX: {"reachable": False, "sessions": []}}
    assert listing(published) == {ALIVE, DEAD}


def test_a_box_without_a_snapshot_keeps_the_fresh_stamped_mirrors_listed(listing):
    assert listing({}) == {ALIVE, DEAD}


def test_a_snapshot_read_failure_keeps_the_fresh_stamped_mirrors_listed(
        tmp_path, monkeypatch, listing):
    def boom(*args, **kwargs):
        raise RuntimeError("snapshot unreadable")

    monkeypatch.setattr(remote_roster, "read_snapshot", boom)
    hub = router.Router([], sessions_dir=tmp_path / "sessions", state_dir=tmp_path / "state",
                        endpoint_dir=tmp_path / "eps")
    rows = [mirror(tmp_path, ALIVE, ALIVE_SID), mirror(tmp_path, DEAD, DEAD_SID)]
    names, _ = hub.roster_rows(snapshot=(rows, rows))
    assert set(names) == {ALIVE, DEAD}
