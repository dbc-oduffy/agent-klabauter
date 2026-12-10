"""A Muse root whose registry row is rewritten is listed once, under its current name, the old address aliased."""
import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1]
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))

from _unimatrix import proc  # noqa: E402
from _unimatrix.adapters import muse  # noqa: E402

SPEC = importlib.util.spec_from_file_location("muse_rename_router", BIN / "unimatrix-peer-router.py")
router_module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(router_module)

ROSTER_SPEC = importlib.util.spec_from_file_location("muse_rename_roster", BIN / "unimatrix-roster.py")
roster = importlib.util.module_from_spec(ROSTER_SPEC)
ROSTER_SPEC.loader.exec_module(roster)

SID = "5e55105a-0000-7000-8000-0000000000aa"
NEW_NAME = "example-retrieval-repo-muse-gipsy-1"


def _write(path, **row):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(row), encoding="utf-8")


@pytest.fixture
def box(tmp_path, monkeypatch):
    home = tmp_path / "settings"
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    pid = os.getpid()
    record = tmp_path / "data" / "muse" / "runtime" / "muse" / "sessions" / f"{SID}.json"
    _write(record, schema_version=1, session_id=SID, target_eligibility="message_capable",
           process_generation_hint=f"pid={pid}")
    _write(home / "unimatrix" / "muse-legs" / f"{SID}.json", session_id=SID, pid=pid,
           proc_start=proc.proc_start(pid), native_record=str(record))
    sessions = tmp_path / "roster"
    sessions.mkdir()
    router = router_module.Router([], sessions_dir=sessions, state_dir=tmp_path / "state",
                                  endpoint_dir=tmp_path / "eps", codex_locks_dir=tmp_path / "codex" / "locks")

    async def skip_listen(_name):
        pass

    monkeypatch.setattr(router, "_spawn_face", skip_listen)
    return home, router


def _rewrite_row(home, name):
    _write(home / "host-sessions" / "muse" / f"{SID}.json", provider="muse", session_id=SID, name=name)


def test_rewritten_registry_row_lists_only_the_new_name_with_the_old_address_aliased(box):
    home, router = box
    asyncio.run(router.refresh_discovered())
    assert list(router.peers) == [f"muse-{SID}"]
    _rewrite_row(home, NEW_NAME)
    asyncio.run(router.refresh_discovered())
    assert list(router.peers) == [NEW_NAME]
    assert router.peers[NEW_NAME]["target"] == SID
    assert router.peers[NEW_NAME]["aliases"] == [f"muse-{SID}"]
    assert muse.sid_for_name(f"muse-{SID}") == SID
    assert muse.sid_for_name(NEW_NAME) == SID


def _name_in_session_index(tmp_path, codename):
    import sqlite3
    db = muse._data_home() / "muse" / "session-index.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE sessions (session_id, session_name, logged_session_name)")
    conn.execute("INSERT INTO sessions VALUES (?, NULL, ?)", (SID, codename))
    conn.commit()
    conn.close()


def test_registered_root_lists_under_its_registry_name_with_its_codename_as_a_send_alias(box, tmp_path):
    home, router = box
    fleet = "agent-klabauter-muse-03-machine-b"
    _rewrite_row(home, fleet)
    _name_in_session_index(tmp_path, "lilac-intruder")
    row = muse.roster_row(SID)
    assert row["name"] == fleet
    assert "lilac-intruder" in row["aliases"] and f"muse-{SID}" in row["aliases"]
    assert muse.sid_for_name("lilac-intruder") == SID
    assert muse.sid_for_name(fleet) == SID
    asyncio.run(router.refresh_discovered())
    assert list(router.peers) == [fleet]


def test_unregistered_root_still_shows_its_codename_with_the_raw_address_aliased(box, tmp_path):
    _name_in_session_index(tmp_path, "lilac-intruder")
    row = muse.roster_row(SID)
    assert row["name"] == "lilac-intruder" and row["aliases"] == [f"muse-{SID}"]
    assert muse.sid_for_name(f"muse-{SID}") == SID


def _far_row(name, sock, vendor="muse", target=SID, aliases=()):
    entry = {"name": name, "sessionId": f"peer-{name}-1", "pid": 1, "messagingSocketPath": sock,
             "vendor": vendor, "target": target}
    if aliases:
        entry["aliases"] = list(aliases)
    return {"entry": entry}


def _kept_after_poll(monkeypatch, old_row, new_row):
    """Far sockets sync_shared still publishes when the old row is gone and the new row is live."""
    sent = {}
    monkeypatch.setattr(roster, "mirror_request", lambda kept, *a, **k: sent.update(kept=sorted(kept)) or {})
    monkeypatch.setattr(roster, "live_sessions", lambda: [])

    def refuse(_request):
        raise OSError

    monkeypatch.setattr(roster, "_mirror_control", refuse)
    cfg = type("Config", (), {"remote": "farbox", "key": "k", "tunnel_remote": None})()
    current = {old_row["entry"]["messagingSocketPath"]: old_row}
    rows = {new_row["entry"]["messagingSocketPath"]: new_row}
    roster.sync_shared({}, current, rows, cfg, {}, print)
    return sent["kept"]


def test_renamed_muse_far_row_drops_the_old_mirror_on_the_first_poll(monkeypatch):
    old = _far_row(f"muse-{SID}", "/far/old.sock")
    new = _far_row(NEW_NAME, "/far/new.sock", aliases=[f"muse-{SID}"])
    assert _kept_after_poll(monkeypatch, old, new) == ["/far/new.sock"]


def test_absent_far_row_with_no_renamed_twin_is_still_kept_for_the_grace_poll(monkeypatch):
    old = _far_row(f"muse-{SID}", "/far/old.sock")
    other = _far_row("other-muse", "/far/other.sock", target="5e55105a-0000-7000-8000-0000000000bb")
    assert _kept_after_poll(monkeypatch, old, other) == ["/far/old.sock", "/far/other.sock"]


def test_non_muse_far_row_under_a_new_name_is_still_kept_for_the_grace_poll(monkeypatch):
    old = _far_row("codex-old", "/far/old.sock", vendor="codex")
    new = _far_row("codex-new", "/far/new.sock", vendor="codex")
    assert _kept_after_poll(monkeypatch, old, new) == ["/far/new.sock", "/far/old.sock"]


def test_legacy_sync_unmirrors_a_renamed_muse_mirror_at_once(tmp_path, monkeypatch):
    mirror = {"vendor": "muse", "target": SID, "name": f"muse-{SID}.farbox", "unimatrixFarName": f"muse-{SID}"}
    _write(tmp_path / "77.json", **mirror)
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(tmp_path))
    far_sids = {NEW_NAME: {"peer-new-1"}}
    rows = {"/far/new.sock": _far_row(NEW_NAME, "/far/new.sock", aliases=[f"muse-{SID}"])}
    assert roster.replaced_by_live_row(77, far_sids, rows)
    assert not roster.replaced_by_live_row(77, far_sids, {})


def test_session_identity_labels_a_registered_muse_root_and_not_an_unregistered_one(box):
    home, _router = box
    entry = {"sessionId": SID, "cwd": "/w"}
    assert roster.session_identity(entry)["vendor"] == "unknown"
    _rewrite_row(home, NEW_NAME)
    assert roster.session_identity(entry)["vendor"] == "muse"
    assert roster.session_identity({**entry, "vendor": "claude"})["vendor"] == "claude"
