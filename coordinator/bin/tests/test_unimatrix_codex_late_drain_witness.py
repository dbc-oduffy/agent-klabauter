"""Replays the Example-Game-Repo codex-machine-a-57 late-drain witness: seven ids age out at the bound, echo 179-286s after enqueue in two batches, and --status reads delivered for each while the doctor names the leg only while the queue is unresolved."""
import asyncio
import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.complete

BIN = Path(__file__).resolve().parents[1]
BOUND_S = 0.4
LATENCIES_S = [179.0, 201.5, 230.0, 247.5, 263.0, 275.0, 286.0]
THR = "01a1b6aa-0000-7000-8000-0000000000ee"
NAME = "codex-a"
CLAUDE, CLAUDE_EP = "claude-sender", "/tmp/cc-test/claude-sender.sock"
if str(BIN) not in sys.path:
    sys.path.insert(0, str(BIN))


def _load(filename, name):
    spec = importlib.util.spec_from_file_location(name, BIN / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pr = _load("unimatrix-peer-router.py", "unimatrix_peer_router_late_drain")
doctor_mod = _load("unimatrix-doctor.py", "unimatrix_doctor_late_drain")
from _unimatrix import message_status  # noqa: E402


def _router(adapter, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("COORDINATOR_SETTINGS_HOME", str(home))
    monkeypatch.setattr(pr, "codex_thread_metadata", lambda h, targets=None: {THR: {}})
    monkeypatch.setattr(pr, "codex_is_sendable_root", lambda row: True)
    monkeypatch.setattr(pr._transport(), "endpoint_exists", lambda ep: True)
    monkeypatch.setattr(pr._liveness(), "codex_holders_live", lambda peers: dict.fromkeys(peers, True))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "claude.json").write_text(json.dumps(
        {"pid": os.getpid(), "name": CLAUDE, "messagingSocketPath": CLAUDE_EP, "sessionId": "claude-sid",
         "startedAt": int(time.time() * 1000)}), encoding="utf-8")
    r = pr.Router([{"name": NAME, "vendor": "codex", "target": THR, "codexPid": 1}],
                  sessions_dir=sessions, state_dir=tmp_path / "state", endpoint_dir=tmp_path,
                  adapters={"codex": adapter})
    monkeypatch.setattr(r, "peer_stale", lambda name: False)

    async def deliver(peer, endpoint, frame):
        return None

    monkeypatch.setattr(r, "_deliver_as_peer", deliver)
    return r, home


def _send(r, text):
    return r._dispatch({"op": "send", "to": NAME, "text": text, "as": CLAUDE})


def _rows(home):
    path = message_status.codex_outcomes_path(home)
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


async def _until(predicate, limit_s=5.0):
    for _ in range(int(limit_s / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def _status(home, msg_id):
    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": str(home)}
    done = subprocess.run([sys.executable, str(BIN / "unimatrix-send.py"), "--status", msg_id],
                          capture_output=True, text=True, env=env, timeout=60)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _doctor(tmp_path, reply):
    out = io.StringIO()
    (tmp_path / "settings" / "bin").mkdir(parents=True, exist_ok=True)
    al = doctor_mod._load("unimatrix_autolink", "unimatrix-autolink.py")
    rc = doctor_mod.main([], out=out, roster=al._roster(), autolink=al, authorized_keys=tmp_path / "authorized_keys",
                         self_names={"me"}, launchctl_list=lambda: "", relay_ps=lambda: "", environ={"PATH": ""},
                         agy_config_dir=tmp_path / "no-agy", is_admin=lambda: False,
                         router_list=lambda: reply, inflight_age_bound_s=BOUND_S)
    return rc, out.getvalue()


def test_seven_aged_ids_echo_late_in_two_batches_and_each_status_reads_delivered(tmp_path, monkeypatch):
    """Seven ids age out at the bound; echoes land in two batches; each id reads delivered, never failed, and the leg's queue ends empty."""
    async def go():
        calls, items, peers = [], [], []
        release = asyncio.Event()

        async def adapter(peer, text):
            calls.append(text)
            items.append(r.outbox[NAME]["inflight"])
            peers.append(peer)
            if peer["on_queued"] is not None:
                peer["on_queued"]()
            await release.wait()
            return "answer"

        r, home = _router(adapter, tmp_path, monkeypatch)
        monkeypatch.setattr(pr, "INFLIGHT_AGE_BOUND_S", BOUND_S)
        sends = [asyncio.create_task(_send(r, "first"))]
        await _until(lambda: len(calls) == 1)
        sends += [asyncio.create_task(_send(r, f"reply-{n}")) for n in range(2, 8)]
        await _until(lambda: len(calls) == 2)
        await asyncio.sleep(0.15)
        unresolved = await r._dispatch({"op": "list"})
        await _until(lambda: r.outbox[NAME]["inflight"] is None
                     and len(r.outbox[NAME].get("outcomes", {})) == 7)
        await asyncio.gather(*sends)
        await r._journal_flush()

        ids = [m["id"] for item in items for m in item["msgs"]]
        assert len(ids) == 7 and len(set(ids)) == 7 and len(calls) == 2  # one enqueue per item, none repeated by the age-out
        aged = r.codex_pending(NAME)
        assert aged["failed"] == [] and set(aged["outcomes"].values()) == {pr.AGED_OUTCOME}
        for msg_id in ids:
            assert "pending past" in _status(home, msg_id)

        for item, offsets in ((items[0], LATENCIES_S[:1]), (items[1], LATENCIES_S[1:])):  # two batches of echoes
            for m, offset in zip(item["msgs"], offsets):
                m["received"] = time.time() - offset
            peers[items.index(item)]["on_echoed"]()
            await r._journal_flush()
            await asyncio.sleep(0.05)
            for done in item["msgs"]:
                line = _status(home, done["id"])
                assert "later turn" in line and "failed" not in line and "not found" not in line
            if item is items[0]:  # the second batch is still pending-aged, never failed, while the first is delivered
                assert all("pending past" in _status(home, m["id"]) for m in items[1]["msgs"])
        release.set()
        await asyncio.gather(*r.tasks, return_exceptions=True)
        await r._journal_flush()

        late = r.codex_pending(NAME)
        assert late["failed"] == [] and late["pending"] == 0 and set(late["outcomes"].values()) == {pr.DELIVERED_LATE_OUTCOME}
        assert len(calls) == 2  # the late echoes did not re-enqueue
        assert sorted(round(v) for v in late["late_latency_s"].values()) == [round(x) for x in LATENCIES_S]
        injected = [row for row in _rows(home) if row["event"] == "injected"]
        assert sorted(row["msg_id"] for row in injected) == sorted(ids)  # exactly one terminal success per id
        assert not [row for row in _rows(home) if row["event"] == "failed"]
        for msg_id in ids:  # the turn's own reply later harvests the id; it is still delivered, never failed
            line = _status(home, msg_id)
            assert line.startswith("queued") and "reply was not forwarded" in line and "failed" not in line and "not found" not in line
        return unresolved

    unresolved = asyncio.run(go())
    entry = unresolved["codex_pending"][NAME]
    assert entry["pending"] == 7 and entry["oldest_age_s"] > BOUND_S and unresolved["ready"][NAME]  # the aged first id is still pending: its text is kept

    rc, out = _doctor(tmp_path, unresolved)
    assert rc == 1
    assert any(line.startswith(f"problem: {NAME}: ready Codex leg holds 7 pending") for line in out.splitlines())

    drained = {**unresolved, "codex_pending": {NAME: {"pending": 0, "oldest_age_s": 0.0, "failed": []}}}
    rc, out = _doctor(tmp_path, drained)
    assert f"{NAME}: ready Codex leg holds" not in out
