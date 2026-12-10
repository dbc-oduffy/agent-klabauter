"""A shared mirror route whose send drew a target mismatch leaves the listing and is rebuilt on the next sync.

The router answers `mirror route is stale` for a route with `misrouted` set; `roster_rows` must not list its
mirror, and the roster sync's next `sync-mirrors` request rebuilds the route from the far row. Hops pinned:
bridge `_mark_misroute` -> router `roster_rows` (what `unimatrix-send.py --list` reads) and
`_sync_mirrors` -> a fresh route.
"""
import asyncio
import importlib.util
import os
import tempfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.spawns_process

BIN = Path(__file__).resolve().parents[1]
REMOTE, FAR_SOCK = "example-operator@machine-a-lan", "/far/cc-socks/cc-msg-7f44.sock"
NAME, SID = "agent-klabauter-7f44", "7f44aaaa-0000-4000-8000-000000000001"


def _load(filename, modname):
    spec = importlib.util.spec_from_file_location(modname, BIN / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


router = _load("unimatrix-peer-router.py", "mirror_route_stale_router")
bridge = _load("unimatrix-bridge.py", "mirror_route_stale_bridge")
roster = router._roster()


def _request(owner, far_pid=7044):
    record = {**owner, roster.FAR_SOCKET_FIELD: FAR_SOCK, "sessionId": SID, "farPid": far_pid, "name": NAME,
              "unimatrixFarName": NAME, "unimatrixRemote": REMOTE, "vendor": "claude", **roster.far_seen_fields()}
    return {"remote": REMOTE, "key": "unused", "owner": owner, "routes": [record]}


def _mismatch(route):
    context = bridge._shared_route.set(route)
    try:
        bridge._mark_misroute()
    finally:
        bridge._shared_route.reset(context)


def _listed(hub):
    names, _rows = hub.roster_rows(snapshot=hub._external_session_snapshot())
    return NAME in names


def _with_hub(tmp_path, monkeypatch, check):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(tmp_path))
    monkeypatch.setattr(roster, "sessions_dir", lambda: str(sessions))

    async def run(endpoint_dir):
        hub = router.Router([], sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=endpoint_dir)
        try:
            await hub.start()
            await check(hub, roster.supervisor_fields())
        finally:
            await hub.stop()

    with tempfile.TemporaryDirectory(dir="/tmp" if os.name != "nt" else None) as endpoints:
        asyncio.run(run(Path(endpoints)))


def test_a_route_that_drew_no_mismatch_stays_listed_and_is_kept_by_the_next_sync(tmp_path, monkeypatch):
    async def check(hub, owner):
        assert (await hub._sync_mirrors(_request(owner)))["ok"]
        route = hub.mirror_routes[(REMOTE, FAR_SOCK)]
        assert _listed(hub)
        assert (await hub._sync_mirrors(_request(owner)))["ok"]
        assert hub.mirror_routes[(REMOTE, FAR_SOCK)] is route and _listed(hub)

    _with_hub(tmp_path, monkeypatch, check)


def test_a_misrouted_shared_route_is_omitted_by_roster_rows(tmp_path, monkeypatch):
    async def check(hub, owner):
        assert (await hub._sync_mirrors(_request(owner)))["ok"]
        route = hub.mirror_routes[(REMOTE, FAR_SOCK)]
        assert _listed(hub)
        _mismatch(route)
        assert route.misrouted.is_set()
        assert not _listed(hub)

    _with_hub(tmp_path, monkeypatch, check)


def test_a_misrouted_shared_route_is_rebuilt_from_the_far_row_by_the_next_sync(tmp_path, monkeypatch):
    async def check(hub, owner):
        assert (await hub._sync_mirrors(_request(owner)))["ok"]
        route = hub.mirror_routes[(REMOTE, FAR_SOCK)]
        _mismatch(route)
        answer = await hub._sync_mirrors(_request(owner))
        assert answer["ok"] and answer["routes"] == [FAR_SOCK]
        rebuilt = hub.mirror_routes[(REMOTE, FAR_SOCK)]
        assert rebuilt is not route and not rebuilt.misrouted.is_set()
        assert _listed(hub)

    _with_hub(tmp_path, monkeypatch, check)


def test_a_misrouted_route_whose_far_row_is_gone_is_dropped_by_the_next_sync(tmp_path, monkeypatch):
    async def check(hub, owner):
        assert (await hub._sync_mirrors(_request(owner)))["ok"]
        _mismatch(hub.mirror_routes[(REMOTE, FAR_SOCK)])
        answer = await hub._sync_mirrors({**_request(owner), "routes": []})
        assert answer["ok"] and answer["routes"] == []
        assert (REMOTE, FAR_SOCK) not in hub.mirror_routes
        assert not _listed(hub)

    _with_hub(tmp_path, monkeypatch, check)
