"""Pins the cost of one working discovery cycle over a registry of thousands of records: directory listings and file opens."""
import asyncio
import collections
import importlib.util
import json
import os
import shutil
import sys
import time
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

BIN = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("unimatrix_peer_router_cost_under_test", BIN / "unimatrix-peer-router.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

pytestmark = [pytest.mark.complete]

RECORDS = 3000
MAX_SESSION_LISTINGS = 2
MAX_OPENS = 20

_EVENTS: list = []
_RECORDING: list = []


def _audit(event, args) -> None:
    if _RECORDING and event in ("open", "os.listdir"):
        _EVENTS.append((event, args[0] if args else None))


sys.addaudithook(_audit)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda home, targets=None: {})
    monkeypatch.setattr(pr.Router, "mirror_stale_dir", str(tmp_path / "mirror-stale"))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "vibe-home"))
    monkeypatch.setattr(pr, "LEG_SCAN_SECONDS", 0.05)
    _EVENTS.clear()
    _RECORDING.clear()
    yield
    _RECORDING.clear()


@pytest.fixture
def root(monkeypatch):
    """The test root; the settings home is inside it, so reads of `host-sessions/<provider>/<sid>.json` count as opens under it."""
    d = Path(tempfile.mkdtemp(prefix="pr-", dir="/tmp" if os.name != "nt" else None))
    for sub in ("sessions", "eps", "state", "grok", "settings"):
        (d / sub).mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(d / "settings"))
    yield d
    shutil.rmtree(d, ignore_errors=True)


def _seed_sessions(sessions: Path, count: int) -> None:
    """`count` live-looking Claude session records, each carrying the bulk a real registry row has."""
    # trap: the router reads a just-written record again, so the seeded registry is aged past that window.
    settled_ns = time.time_ns() - 10 * pr.ROW_SETTLE_NS
    for n in range(count):
        (sessions / f"seed-{n}.json").write_text(json.dumps({
            "name": f"seed-{n}-machine-a", "pid": os.getpid(), "sessionId": f"sid-seed-{n}",
            "messagingSocketPath": f"/s/seed-{n}.sock", "cwd": f"/w/seed-{n}", "repo": f"seed-{n}",
            "notes": "x" * 1500}), encoding="utf-8")
        os.utime(sessions / f"seed-{n}.json", ns=(settled_ns, settled_ns))


def _live_session(sessions: Path, name: str, endpoint: str) -> None:
    (sessions / f"{name}.json").write_text(json.dumps(
        {"name": name, "pid": os.getpid(), "messagingSocketPath": endpoint, "sessionId": f"sid-{name}"}),
        encoding="utf-8")


def _router(root: Path) -> "pr.Router":
    # grok_home makes every discovery cycle list the whole session registry, as the live router's did.
    return pr.Router([], sessions_dir=root / "sessions", state_dir=root / "state", endpoint_dir=root / "eps",
                     adapters={}, grok_home=str(root / "grok"))


def _seed_discovered_face(r: "pr.Router") -> str:
    """One discovered face, so `_prune_gone_peers` reads the registry for it. The real `_live_discovered` still runs."""
    name = "disc-grok"
    peer = {"name": name, "vendor": "grok", "target": "sid-disc-grok"}
    real_live = r._live_discovered
    r._live_discovered = lambda: {**real_live(), name: dict(peer)}
    r.peers[name] = dict(peer)
    r.locks[name] = asyncio.Lock()
    r.discovered.add(name)
    r.faces[name] = SimpleNamespace(poll=lambda: None, close=lambda: None, reg=SimpleNamespace(
        data={"name": name, "pid": os.getpid(), "vendor": "grok"}, write=lambda: None, retire=lambda: None))
    return name


def _seed_transport_binding(r: "pr.Router", sessions: Path) -> str:
    """One saved transport binding whose origin session is live, bound already, so the cycle reads the registry for it."""
    _live_session(sessions, "origin-session", "/s/origin.sock")
    row = json.loads((sessions / "origin-session.json").read_text(encoding="utf-8"))
    box = pr._contract().agent_row(row, pr._contract().local_box())["box"]
    identity = ["claude", box, row["sessionId"]]
    binding = {"source": "origin-session", "destination": "disc-grok",
               "source_id": identity, "destination_id": None}
    name = r._transport_name(binding)
    r.transport_origins[name] = binding
    r.transport_sources[name] = binding["source"]
    r.transport_targets[name] = binding["destination"]
    r.transport_servers[name] = (None, SimpleNamespace(data={"name": name, "pid": os.getpid()}, endpoint=None,
                                                       remove=lambda: None))
    return name


def _group_by_directory(events) -> dict:
    groups = collections.Counter()
    for event, path in events:
        if event == "open" and isinstance(path, (str, bytes, os.PathLike)):
            groups[os.path.dirname(os.fsdecode(path))] += 1
    return dict(groups)


def _measure_working_cycle(root: Path) -> dict:
    """Runs `_scan_discovered`: one cycle to warm the router, one record changed, then the first cycle that is not skipped."""
    _seed_sessions(root / "sessions", RECORDS)
    sessions = root / "sessions"
    cycles = []

    async def go():
        r = _router(root)
        marks = {}
        real_check = r.check_control_socket
        real_record = r._record_discovery_cycle

        async def check():
            marks["start"] = len(_EVENTS)
            await real_check()

        def record(cycle_start, phases, skipped=False):
            real_record(cycle_start, phases, skipped=skipped)
            cycles.append({"skipped": skipped, "cpu_ms": r.discovery_cycles[-1]["cpu_ms"],
                           "events": list(_EVENTS[marks.get("start", 0):])})

        r.check_control_socket = check
        r._record_discovery_cycle = record
        await r.start()
        r.scanner.cancel()
        try:
            await r.scanner
        except asyncio.CancelledError:
            pass
        _seed_discovered_face(r)
        _seed_transport_binding(r, sessions)
        scan = asyncio.create_task(r._scan_discovered())
        _RECORDING.append(True)
        try:
            for _ in range(600):
                if cycles:
                    break
                await asyncio.sleep(0.05)
            assert cycles, "the warm-up cycle never finished"
            seen = len(cycles)
            changed = sessions / "seed-0.json"
            replacement = sessions / "seed-0.json.new"
            replacement.write_text(json.dumps({"name": "seed-0-machine-a", "pid": os.getpid(), "sessionId": "sid-seed-0",
                                               "messagingSocketPath": "/s/seed-0.sock", "notes": "changed"}),
                                   encoding="utf-8")
            os.replace(replacement, changed)
            for _ in range(600):
                if any(not c["skipped"] for c in cycles[seen:]):
                    break
                await asyncio.sleep(0.05)
        finally:
            _RECORDING.clear()
            scan.cancel()
            try:
                await scan
            except asyncio.CancelledError:
                pass
            r.stop_requested.set()
            await r.drain()
            await r.stop()
        working = [c for c in cycles[seen:] if not c["skipped"]]
        assert working, "no working cycle ran after the record changed"
        return working[0]

    return asyncio.run(go())


def test_a_working_discovery_cycle_lists_the_registry_at_most_twice_and_opens_few_files(root):
    cycle = _measure_working_cycle(root)
    events = [(e, p) for e, p in cycle["events"]]
    listings = [p for e, p in events if e == "os.listdir" and os.fsdecode(p) == str(root / "sessions")]
    opens = [(e, p) for e, p in events if e == "open" and isinstance(p, (str, bytes, os.PathLike))
             and os.fsdecode(p).startswith(str(root))]
    print(f"working cycle: cpu_ms={cycle['cpu_ms']} session_listings={len(listings)} opens_under_root={len(opens)}")
    by_directory = {os.path.relpath(d, root): n for d, n in _group_by_directory(opens).items()}
    print("opens by directory under the root:", json.dumps(by_directory, indent=1, sort_keys=True))
    over = []
    if len(listings) > MAX_SESSION_LISTINGS:
        over.append(f"{len(listings)} listings of the sessions directory in one cycle (at most {MAX_SESSION_LISTINGS})")
    if len(opens) > MAX_OPENS:
        over.append(f"{len(opens)} files opened under the test root in one cycle (at most {MAX_OPENS})")
    assert not over, "; ".join(over)
